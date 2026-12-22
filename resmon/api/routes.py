"""The seven JSON endpoints of API_SPECIFICATION.md §4.

Every handler opens its own **read-only** connection (DATABASE_DESIGN.md §4) and closes it in the
same request, so the API can never modify history. Errors are raised as :class:`ApiError` and
rendered by ``app.py`` into the single error envelope.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from resmon import export, forecast, report
from resmon.alerts import (
    AlertDeliveryError,
    AlertsDisabledError,
    AlertService,
    AlertTestLimiter,
    ChannelNotConfiguredError,
)
from resmon.anomaly.detector import static_limits
from resmon.api.auth import (
    SESSION_COOKIE,
    AuthManager,
    cookie_is_secure,
    request_mode,
    request_session,
    session_cookie,
)
from resmon.collector import container as container_mod
from resmon.collector.breakdowns import not_collecting_payloads
from resmon.collector.runner import CollectorStatus
from resmon.config import Config
from resmon.hosts import LOCAL_HOST_ID, UnknownHost
from resmon.ingest import SYSTEM_KEY as AGENT_SYSTEM_KEY
from resmon.replay import replay
from resmon.storage import repository
from resmon.storage.db import SCHEMA_VERSION, StorageUnavailable, connect, connect_readonly
from resmon.thresholds import (
    DEFAULT_PREVIEW_WINDOW,
    THRESHOLD_WINDOWS_MS,
    ThresholdManager,
    apply_values,
    effective_values,
    resolve_anomaly_config,
    resolve_override,
    settings_payload,
    validate_proposed,
    values_from_anomaly,
)

router = APIRouter(prefix="/api/v1", tags=["resmon"])

WINDOWS_MS: dict[str, int] = {
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "1h": 3_600_000,
    "6h": 6 * 3_600_000,
    "24h": 24 * 3_600_000,
}
FUTURE_TOLERANCE_MS = 60_000
MAX_EVENTS = 1000


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers


def _now_ms() -> int:
    return int(time.time() * 1000)


def _config(request: Request) -> Config:
    return request.app.state.config


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


HostQuery = Query(default=None, max_length=32,
                  description="Host id (v2 Phase 10); default and 'local' = this server's database")


def _db_path(request: Request, host: str | None) -> str:
    """The database to read for this request: demo, the local host, or a registered agent host."""
    mode = request_mode(request)
    if mode == "locked":
        raise ApiError(401, "unauthorized", "login required")
    if mode == "demo":
        if host not in (None, "", LOCAL_HOST_ID):
            raise ApiError(404, "not_found", "unknown host")  # guests never see real host ids
        demo = request.app.state.demo
        demo.ensure_current()
        return str(demo.path)
    try:
        return str(request.app.state.hosts.get(host).db_path)
    except UnknownHost:
        raise ApiError(404, "not_found", f"unknown host {host!r}") from None


def _host_interval_ms(request: Request, con: sqlite3.Connection) -> int:
    """The sampling interval of the selected host: the local config, or the agent's newest sample."""
    interval = _config(request).collector.interval_ms
    if _selected_host(request) != LOCAL_HOST_ID:
        latest = repository.latest_sample(con)
        if latest is not None:
            interval = int(latest["interval_ms"])
    return interval


def _selected_host(request: Request) -> str:
    return request.query_params.get("host") or LOCAL_HOST_ID


def _local_only(request: Request, what: str) -> None:
    """Routes about this server's own collector, alerts or editable thresholds."""
    host = _selected_host(request)
    if host != LOCAL_HOST_ID:
        _db_path(request, host)  # unknown hosts are still 404
        raise ApiError(400, "invalid_parameter",
                       f"{what} is only available for the local host; agents use their own config")


def get_con(request: Request, host: str | None = HostQuery) -> Iterator[sqlite3.Connection]:
    db_path = _db_path(request, host)
    try:
        con = connect_readonly(db_path)
    except StorageUnavailable as exc:
        raise ApiError(503, "storage_unavailable", str(exc)) from exc
    try:
        yield con
    except sqlite3.Error as exc:
        raise ApiError(503, "storage_unavailable", f"database error: {exc}") from exc
    finally:
        con.close()


ReadConnection = Annotated[sqlite3.Connection, Depends(get_con)]


def _require_owner(request: Request) -> None:
    """Owner-only routes stay open in local auth-off mode, like the rest of the API."""
    if request.app.state.auth.enabled and request_mode(request) != "owner":
        raise ApiError(401, "unauthorized", "login required")


async def _json_body(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        raise ApiError(400, "invalid_request", "send a JSON body")
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError) as exc:
        raise ApiError(400, "invalid_request", "invalid JSON body") from exc
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_request", "JSON body must be an object")
    return body


@contextmanager
def _write_con(request: Request) -> Iterator[sqlite3.Connection]:
    """Short write connection for alert management endpoints (never used for samples)."""
    try:
        con = connect(_config(request).storage.path)
    except (sqlite3.Error, OSError) as exc:
        raise ApiError(503, "storage_unavailable", "storage unavailable") from exc
    try:
        yield con
    except sqlite3.Error as exc:
        raise ApiError(503, "storage_unavailable", f"database error: {exc}") from exc
    finally:
        con.close()


# --------------------------------------------------------------------------------------
# 0. Auth and session endpoints (v2 Phase 1)
# --------------------------------------------------------------------------------------


@router.get("/auth/session")
def api_auth_session(request: Request) -> dict[str, Any]:
    """Public session state used by the site and dashboard to render the right mode."""
    auth: AuthManager = request.app.state.auth
    session = request_session(request)
    return {
        "mode": request_mode(request),
        "authenticated": session is not None,
        "auth_enabled": auth.enabled,
        "demo_enabled": bool(request.app.state.demo_enabled),
        "csrf_token": session["csrf"] if session else None,
    }


@router.post("/auth/login")
async def api_auth_login(request: Request) -> JSONResponse:
    auth: AuthManager = request.app.state.auth
    if not auth.enabled:
        raise ApiError(400, "auth_disabled", "authentication is not enabled")
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        raise ApiError(400, "invalid_request", "send a JSON body")
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError) as exc:
        raise ApiError(400, "invalid_request", "invalid JSON body") from exc
    password = body.get("password") if isinstance(body, dict) else None
    if not isinstance(password, str) or password == "":
        raise ApiError(400, "invalid_request", "password is required")

    client = _client_key(request)
    retry = auth.retry_after(client)
    if retry:
        raise ApiError(
            429,
            "rate_limited",
            "too many login attempts",
            {"retry_after_s": retry},
            headers={"Retry-After": str(retry)},
        )
    if not auth.verify_password(password):
        auth.record_failure(client)
        raise ApiError(401, "unauthorized", "invalid password")

    auth.clear_failures(client)
    existing = session_cookie(request)
    if existing:
        auth.revoke_cookie(existing)
    cookie_value, csrf, max_age = auth.create_session()
    response = JSONResponse({
        "ok": True,
        "mode": "owner",
        "csrf_token": csrf,
        "expires_in_s": max_age,
    })
    response.set_cookie(
        key=SESSION_COOKIE,
        value=cookie_value,
        max_age=max_age,
        path="/",
        secure=cookie_is_secure(request),
        httponly=True,
        samesite="lax",
    )
    return response


@router.post("/auth/logout")
def api_auth_logout(request: Request) -> JSONResponse:
    auth: AuthManager = request.app.state.auth
    if not auth.enabled:
        raise ApiError(400, "auth_disabled", "authentication is not enabled")
    auth.revoke_cookie(session_cookie(request))
    response = JSONResponse({"ok": True})
    response.delete_cookie(
        key=SESSION_COOKIE,
        path="/",
        secure=cookie_is_secure(request),
        httponly=True,
        samesite="lax",
    )
    return response


def _range(from_ms: int | None, to_ms: int | None, default_span_ms: int) -> tuple[int, int]:
    now = _now_ms()
    to_v = now if to_ms is None else min(to_ms, now + FUTURE_TOLERANCE_MS)
    from_v = to_v - default_span_ms if from_ms is None else from_ms
    if from_v >= to_v:
        raise ApiError(400, "invalid_range", "from must be less than to",
                       {"from": from_v, "to": to_v})
    return from_v, to_v


# --------------------------------------------------------------------------------------
# 1. GET /api/v1/health
# --------------------------------------------------------------------------------------


def collector_state(status: CollectorStatus, age_ms: int | None, interval_ms: int) -> str:
    """``running``, ``stalled`` or ``stopped``; shared by ``/health`` and ``/metrics``."""
    if not status.expected or status.state == "failed":
        return "stopped"
    if age_ms is not None and age_ms > max(3 * interval_ms, 5000):
        return "stalled"
    return "running"


@router.get("/health")
def api_health(request: Request, host: str | None = HostQuery) -> dict[str, Any]:
    """Liveness and degradation report (FR-20). Always 200; ``status`` carries the verdict."""
    mode = request_mode(request)
    if mode == "locked":
        return {"status": "ok", "app_version": request.app.version}
    if mode == "demo":
        _db_path(request, host)  # only the sample host exists for guests
        return request.app.state.demo.health_payload()
    config = _config(request)
    db_path = _db_path(request, host)
    agent = host not in (None, "", LOCAL_HOST_ID)
    status: CollectorStatus = request.app.state.collector
    if agent:
        # An agent's collector runs elsewhere; freshness comes from the newest ingested sample.
        status = CollectorStatus(expected=True, state="running")
    warnings: list[str] = []

    latest: dict[str, Any] | None = None
    counts: dict[str, Any] = {}
    storage_ok = True
    override: dict[str, float | int] | None = None
    try:
        con = connect_readonly(db_path)
        try:
            latest = repository.latest_sample(con)
            counts = repository.table_counts(con)
            raw_override = repository.get_app_setting_json(con, repository.THRESHOLDS_KEY)
        finally:
            con.close()
        override = resolve_override(raw_override, config.anomaly)
    except (StorageUnavailable, sqlite3.Error) as exc:
        storage_ok = False
        warnings.append(f"storage: {exc}")

    writable = storage_ok and os.access(db_path, os.W_OK)
    now = _now_ms()
    last_ts = status.last_sample_ts_ms or (latest["ts_ms"] if latest else None)
    age = None if last_ts is None else max(0, now - last_ts)
    interval = config.collector.interval_ms
    if agent:
        interval = int(latest["interval_ms"]) if latest else interval

    state = collector_state(status, age, interval)
    if status.expected and status.state == "failed":
        warnings.append(f"collector failed: {status.last_error}")

    availability = dict(latest["availability"]) if latest else {}
    for group, value in availability.items():
        if value != "ok":
            warnings.append(f"{group.replace('_', ' ')}: {value}")
    container = (_agent_system(db_path).get("container") if agent else None) \
        or _container_payload(request)
    for metric, reason in (container.get("fallbacks") or {}).items():
        warnings.append(f"container {metric}: cgroup read failed ({reason}); showing host values")

    if (not writable or status.write_errors > 0 or "error" in availability.values()
            or status.state == "failed"):
        verdict = "degraded"
    elif state == "stalled":
        verdict = "stalled"
    else:
        verdict = "ok"

    size = os.path.getsize(db_path) if os.path.exists(db_path) else 0
    wal = db_path + "-wal"
    anomaly_config = resolve_anomaly_config(config.anomaly, override)
    limits = static_limits(anomaly_config)
    return {
        "status": verdict,
        "app_version": request.app.version,
        "uptime_s": round(time.monotonic() - request.app.state.started_monotonic, 1),
        "collector": {
            "state": state,
            "run_id": status.run_id if status.expected else None,
            "interval_ms": interval,
            "last_sample_ts_ms": last_ts,
            "last_sample_age_ms": age,
            "samples_written": status.samples_written,
            "samples_skipped": status.samples_skipped,
            "write_errors": status.write_errors,
            "metric_errors": status.metric_errors,
            "overhead": status.overhead or None,
        },
        "storage": {
            "schema_version": SCHEMA_VERSION if storage_ok else None,
            "writable": writable,
            "size_bytes": size,
            "wal_bytes": os.path.getsize(wal) if os.path.exists(wal) else 0,
            "sample_rows": counts.get("samples"),
            "oldest_sample_ts_ms": counts.get("oldest_ts_ms"),
            "last_prune_ts_ms": status.last_prune_ts_ms,
        },
        "metrics_available": availability,
        "container": {key: container.get(key) for key in
                      ("detected", "cgroup_version", "cpu_source", "memory_source")},
        "host": {"id": host or LOCAL_HOST_ID, "kind": "agent" if agent else "local"},
        "thresholds": {
            "cpu_percent": limits["cpu"],
            "memory_percent": limits["memory"],
            "disk_read_bps": limits["disk_read"],
            "disk_write_bps": limits["disk_write"],
            "net_sent_bps": limits["net_sent"],
            "net_recv_bps": limits["net_recv"],
            "trigger_samples": anomaly_config.trigger_samples,
            "clear_samples": anomaly_config.clear_samples,
            "clear_margin_pct": anomaly_config.clear_margin_pct,
            "clear_margin_ratio": anomaly_config.clear_margin_ratio,
        },
        "events": {"total": counts.get("events"), "open": counts.get("open_events")},
        "warnings": warnings,
    }


# --------------------------------------------------------------------------------------
# 2. GET /api/v1/system
# --------------------------------------------------------------------------------------


@router.get("/system")
def api_system(request: Request, host: str | None = HostQuery) -> dict[str, Any]:
    """Static host facts captured once at startup (§4.2), or the facts an agent reported."""
    db_path = _db_path(request, host)  # 401 / 404 first
    if request_mode(request) == "demo":
        return request.app.state.demo.system_payload()
    if host in (None, "", LOCAL_HOST_ID):
        return {**request.app.state.system, "container": _container_payload(request),
                "host_id": LOCAL_HOST_ID}
    reported = _agent_system(db_path)
    if not reported:
        raise ApiError(404, "not_found", f"host {host!r} has not reported its system facts yet")
    return {**reported, "host_id": host, "processes_enabled": False,
            "container": reported.get("container") or container_mod.not_collecting_payload()}


def _agent_system(db_path: str) -> dict[str, Any]:
    """System facts stored by the last agent batch ({} when none or unreadable)."""
    try:
        con = connect_readonly(db_path)
    except StorageUnavailable:
        return {}
    try:
        value = repository.get_app_setting_json(con, AGENT_SYSTEM_KEY)
    except sqlite3.Error:
        value = None
    finally:
        con.close()
    return value if isinstance(value, dict) else {}


def _container_payload(request: Request) -> dict[str, Any]:
    """v2 Phase 9: which CPU/memory view the collector in this process uses."""
    state = getattr(request.app.state, "container", None)
    return state.payload() if state is not None else container_mod.not_collecting_payload()


# --------------------------------------------------------------------------------------
# 3. GET /api/v1/samples/latest
# --------------------------------------------------------------------------------------


@router.get("/samples/latest")
def api_samples_latest(con: ReadConnection) -> dict[str, Any]:
    """The newest stored sample (FR-08). 404 until the first sample exists."""
    latest = repository.latest_sample(con)
    if latest is None:
        raise ApiError(404, "not_found", "no samples recorded yet")
    return latest


# --------------------------------------------------------------------------------------
# 4. GET /api/v1/samples
# --------------------------------------------------------------------------------------


@router.get("/samples")
def api_samples(
    request: Request,
    con: ReadConnection,
    from_ms: int | None = Query(default=None, alias="from", ge=0),
    to_ms: int | None = Query(default=None, alias="to", ge=0),
    bucket: int | None = Query(default=None, ge=1),
) -> dict[str, Any]:
    """Historical series, bucketed so that it never exceeds ``max_points`` (FR-09, P-10)."""
    config = _config(request)
    mode = request_mode(request)
    from_v, to_v = _range(from_ms, to_ms, WINDOWS_MS["5m"])
    interval = (request.app.state.demo.INTERVAL_MS if mode == "demo"
                else _host_interval_ms(request, con))
    max_points = config.api.max_points
    bucket_ms = repository.choose_bucket_ms(
        from_v, to_v, interval_ms=interval, max_points=max_points, requested=bucket)
    points = repository.series(con, from_ms=from_v, to_ms=to_v, bucket_ms=bucket_ms)
    if len(points) > max_points:  # boundary alignment can add one partial bucket
        points = points[-max_points:]
    oldest = repository.oldest_sample_ts(con)
    retention_cutoff = _now_ms() - config.storage.retention_days.samples * repository.DAY_MS
    return {
        "from_ms": from_v,
        "to_ms": to_v,
        "requested_bucket_ms": bucket or 0,
        "bucket_applied_ms": bucket_ms,
        "max_points": max_points,
        "point_count": len(points),
        "retention_limited": bool(
            config.storage.retention_days.samples > 0 and from_v < retention_cutoff
            and oldest is not None and oldest > from_v
        ),
        "oldest_sample_ts_ms": oldest,
        "interval_ms": interval,
        "points": points,
    }


# --------------------------------------------------------------------------------------
# 5. GET /api/v1/events
# --------------------------------------------------------------------------------------


@router.get("/events")
def api_events(
    con: ReadConnection,
    from_ms: int | None = Query(default=None, alias="from", ge=0),
    to_ms: int | None = Query(default=None, alias="to", ge=0),
    metric: str | None = Query(default=None),
    rule: str | None = Query(default=None),
    status: str = Query(default="all"),
    limit: int = Query(default=100, ge=1),
) -> dict[str, Any]:
    """Anomaly episodes overlapping the range, newest first (FR-12)."""
    if metric is not None and metric not in repository.METRICS:
        raise ApiError(400, "invalid_parameter", f"unknown metric {metric!r}",
                       {"allowed": list(repository.METRICS)})
    if rule is not None and rule not in repository.RULES:
        raise ApiError(400, "invalid_parameter", f"unknown rule {rule!r}",
                       {"allowed": list(repository.RULES)})
    if status not in ("all", "open", "closed"):
        raise ApiError(400, "invalid_parameter", f"unknown status {status!r}",
                       {"allowed": ["all", "open", "closed"]})
    from_v, to_v = _range(from_ms, to_ms, WINDOWS_MS["24h"])
    events = repository.list_events(con, from_ms=from_v, to_ms=to_v, metric=metric, rule=rule,
                                    status=status, limit=min(limit, MAX_EVENTS))
    return {
        "from_ms": from_v,
        "to_ms": to_v,
        "count": len(events),
        "open_count": sum(1 for e in events if e["is_open"]),
        "events": events,
    }


# --------------------------------------------------------------------------------------
# 6. GET /api/v1/events/{id}
# --------------------------------------------------------------------------------------


@router.get("/events/{event_id}")
def api_event(event_id: int, con: ReadConnection) -> dict[str, Any]:
    """One episode including its ``detail`` JSON (FR-13)."""
    event = repository.get_event(con, event_id)
    if event is None:
        raise ApiError(404, "not_found", f"event {event_id} not found")
    return event


# --------------------------------------------------------------------------------------
# 7. GET /api/v1/summary
# --------------------------------------------------------------------------------------


@router.get("/summary")
def api_summary(
    con: ReadConnection,
    window: str = Query(default="1h"),
    from_ms: int | None = Query(default=None, alias="from", ge=0),
    to_ms: int | None = Query(default=None, alias="to", ge=0),
) -> dict[str, Any]:
    """Min/avg/max/p95 per metric over a window (report numbers)."""
    if (from_ms is None) != (to_ms is None):
        raise ApiError(400, "invalid_parameter", "from and to must be given together")
    if from_ms is None:
        if window not in WINDOWS_MS:
            raise ApiError(400, "invalid_parameter", f"unknown window {window!r}",
                           {"allowed": list(WINDOWS_MS)})
        from_v, to_v = _range(None, None, WINDOWS_MS[window])
    else:
        from_v, to_v = _range(from_ms, to_ms, WINDOWS_MS["1h"])
    return repository.summary(con, from_ms=from_v, to_ms=to_v)


# --------------------------------------------------------------------------------------
# 8. GET /api/v1/processes  (OE-01, opt-in)
# --------------------------------------------------------------------------------------


@router.get("/processes")
def api_processes(request: Request, host: str | None = HostQuery) -> dict[str, Any]:
    """Top processes by CPU and by RSS from the cached snapshot; never scans per request.

    Disabled unless the server was started with ``--processes`` / ``api.expose_processes``,
    because process names are visible to anyone who can reach the API (SYSTEM_ARCHITECTURE §9).
    Demo mode returns fictional process rows instead of real process names.
    """
    mode = request_mode(request)
    if mode == "locked":
        raise ApiError(401, "unauthorized", "login required")
    if mode == "demo":
        _db_path(request, host)
        return request.app.state.demo.processes_payload()
    if host not in (None, "", LOCAL_HOST_ID):
        _db_path(request, host)
        raise ApiError(404, "not_found", "process data is only kept for the local host")
    monitor = request.app.state.processes
    if monitor is None:
        raise ApiError(404, "not_found", "process data is disabled; start with --processes "
                                         "or set api.expose_processes = true")
    snapshot = monitor.latest
    if snapshot is None:
        raise ApiError(503, "not_ready", "first process scan still running")
    return {**snapshot, "age_ms": max(0, _now_ms() - snapshot["ts_ms"]),
            "refresh_ms": int(monitor.refresh_s * 1000)}


# --------------------------------------------------------------------------------------
# 8d. GET /api/v1/volumes and /api/v1/interfaces  (v2 Phase 5, live only)
# --------------------------------------------------------------------------------------


def _breakdown_payload(request: Request, kind: str, host: str | None) -> dict[str, Any]:
    mode = request_mode(request)
    if mode == "locked":
        raise ApiError(401, "unauthorized", "login required")
    _db_path(request, host)  # unknown host: 404
    if mode == "demo":
        demo = request.app.state.demo
        return demo.volumes_payload() if kind == "volumes" else demo.interfaces_payload()
    monitor = request.app.state.breakdowns
    if host not in (None, "", LOCAL_HOST_ID):
        volumes, interfaces = not_collecting_payloads(_config(request).collector.interval_ms)
        payload = volumes if kind == "volumes" else interfaces
        return {**payload, "reason": "live breakdowns are only kept for the local host"}
    if monitor is None:
        volumes, interfaces = not_collecting_payloads(_config(request).collector.interval_ms)
        return volumes if kind == "volumes" else interfaces
    return monitor.volumes_payload() if kind == "volumes" else monitor.interfaces_payload()


@router.get("/volumes")
def api_volumes(request: Request, host: str | None = HostQuery) -> dict[str, Any]:
    """Live per-volume occupancy, rescanned every C-03 stride; never stored."""
    return _breakdown_payload(request, "volumes", host)


@router.get("/interfaces")
def api_interfaces(request: Request, host: str | None = HostQuery) -> dict[str, Any]:
    """Live per-adapter send/receive rates, refreshed every interval; never stored."""
    return _breakdown_payload(request, "interfaces", host)


# --------------------------------------------------------------------------------------
# 8e. GET /api/v1/forecast and /api/v1/report  (v2 Phase 6)
# --------------------------------------------------------------------------------------


@router.get("/forecast")
def api_forecast(
    request: Request,
    con: ReadConnection,
    window: str = Query(default=forecast.DEFAULT_WINDOW),
) -> dict[str, Any]:
    """Linear disk-space trend for the monitored path; demo guests get the sample disk."""
    if window not in forecast.WINDOWS_MS:
        raise ApiError(422, "invalid_parameter",
                       f"window must be one of {', '.join(forecast.WINDOWS_MS)}")
    return forecast.forecast_window(con, window=window, now_ms=_now_ms(),
                                    settings=_config(request).forecast)


@router.get("/report")
def api_report(
    request: Request,
    con: ReadConnection,
    window: str | None = Query(default=None),
    from_ms: int | None = Query(default=None, alias="from", ge=0),
    to_ms: int | None = Query(default=None, alias="to", ge=0),
) -> Response:
    """Standalone HTML report download. Demo guests get only the sample report."""
    now = _now_ms()
    try:
        start, end = report.resolve_range(window=window, from_ms=from_ms, to_ms=to_ms,
                                          now_ms=now)
    except report.ReportError as exc:
        code = "invalid_parameter" if "window" in str(exc) else "invalid_range"
        raise ApiError(400, code, str(exc)) from exc
    config = _config(request)
    if request_mode(request) == "demo":
        inputs = report.demo_inputs(config, from_ms=start, to_ms=end, now_ms=now,
                                    interval_ms=request.app.state.demo.INTERVAL_MS)
    else:
        inputs = report.owner_inputs(con, config, from_ms=start, to_ms=end, now_ms=now)
        if _selected_host(request) != LOCAL_HOST_ID:
            inputs = dataclasses.replace(inputs, interval_ms=_host_interval_ms(request, con))
    document = report.build(con, inputs)
    name = report.filename(start, end)
    return Response(content=document, media_type="text/html; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --------------------------------------------------------------------------------------
# 9. GET /api/v1/export  (OE-02)
# --------------------------------------------------------------------------------------


@router.get("/export")
def api_export(
    request: Request,
    from_ms: int | None = Query(default=None, alias="from", ge=0),
    to_ms: int | None = Query(default=None, alias="to", ge=0),
    fmt: str = Query(default="csv", alias="format"),
    layout: str = Query(default="long"),
    dataset: str = Query(default="samples"),
    host: str | None = HostQuery,
) -> StreamingResponse:
    """Download a bounded range as CSV or JSON (D-029). ``from`` and ``to`` are required."""
    try:
        export.validate(from_ms, to_ms, fmt=fmt, layout=layout, dataset=dataset)
    except export.ExportError as exc:
        raise ApiError(400, "invalid_range" if "range" in str(exc) or "from" in str(exc)
                       else "invalid_parameter", str(exc)) from exc
    assert from_ms is not None and to_ms is not None
    db_path = _db_path(request, host)
    try:
        connect_readonly(db_path).close()  # fail fast with 503 before streaming starts
    except StorageUnavailable as exc:
        raise ApiError(503, "storage_unavailable", str(exc)) from exc

    def body() -> Iterator[str]:
        # The response outlives this handler, so the generator owns its own connection.
        con = connect_readonly(db_path)
        try:
            yield from export.stream(con, from_ms=from_ms, to_ms=to_ms, fmt=fmt,
                                     layout=layout, dataset=dataset)
        finally:
            con.close()

    name = export.filename(from_ms, to_ms, fmt=fmt, dataset=dataset)
    media = "text/csv; charset=utf-8" if fmt == "csv" else "application/json"
    return StreamingResponse(body(), media_type=media,
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --------------------------------------------------------------------------------------
# 10. GET /api/v1/cores  (per-core CPU heatmap)
# --------------------------------------------------------------------------------------


@router.get("/cores")
def api_cores(
    con: ReadConnection,
    from_ms: int | None = Query(default=None, alias="from", ge=0),
    to_ms: int | None = Query(default=None, alias="to", ge=0),
    columns: int = Query(default=120, ge=10, le=400),
) -> dict[str, Any]:
    """Per-logical-core CPU % as a ``cores x columns`` matrix of bucket averages."""
    from_v, to_v = _range(from_ms, to_ms, WINDOWS_MS["5m"])
    return repository.core_heatmap(con, from_ms=from_v, to_ms=to_v, columns=columns)


# --------------------------------------------------------------------------------------
# 11. Alert delivery management (v2 Phase 2)
# --------------------------------------------------------------------------------------


@router.get("/alerts")
def api_alerts(request: Request, con: ReadConnection) -> dict[str, Any]:
    """Non-secret alert settings, channel states, mute state, and delivery counts."""
    _require_owner(request)
    _local_only(request, "alert delivery")
    service: AlertService = request.app.state.alerts
    return service.settings_payload(con)


@router.get("/alerts/deliveries")
def api_alert_deliveries(
    request: Request,
    con: ReadConnection,
    event_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=50, ge=1),
) -> dict[str, Any]:
    """Delivery history, newest first. ``limit`` is capped at 200."""
    _require_owner(request)
    _local_only(request, "alert delivery")
    capped = min(limit, 200)
    rows = repository.list_alert_deliveries(con, event_id=event_id, limit=capped)
    return {"count": len(rows), "limit": capped, "deliveries": rows}


@router.post("/alerts/test")
async def api_alerts_test(request: Request) -> dict[str, Any]:
    """Send one test message to a configured channel. Owner-only and rate-limited."""
    _require_owner(request)
    service: AlertService = request.app.state.alerts
    if not service.config.alerts.enabled:
        raise ApiError(400, "alerts_disabled", "alerts are disabled")
    limiter: AlertTestLimiter = request.app.state.alert_test_limiter
    client = _client_key(request)
    retry = limiter.retry_after(client)
    if retry:
        raise ApiError(
            429,
            "rate_limited",
            "too many test messages",
            {"retry_after_s": retry},
            headers={"Retry-After": str(retry)},
        )
    if request.headers.get("content-length", "0") == "0" and not request.headers.get(
        "content-type"
    ):
        body: dict[str, Any] = {}
    else:
        body = await _json_body(request)
    channel = body.get("channel")
    if channel is None:
        active = service.ready_channels()
        if len(active) == 1:
            channel = active[0]
    if not isinstance(channel, str) or channel not in repository.ALERT_CHANNELS:
        raise ApiError(
            400,
            "invalid_parameter",
            f"unknown channel {channel!r}",
            {"allowed": list(repository.ALERT_CHANNELS)},
        )
    limiter.record(client)
    with _write_con(request) as con:
        try:
            delivery = service.send_test(con, channel)
        except AlertsDisabledError as exc:
            raise ApiError(400, "alerts_disabled", str(exc)) from exc
        except ChannelNotConfiguredError as exc:
            raise ApiError(400, "channel_not_configured", str(exc)) from exc
        except AlertDeliveryError as exc:
            details = {"channel": exc.channel}
            if exc.delivery is not None:
                details["delivery_id"] = exc.delivery["id"]
            raise ApiError(502, "delivery_failed", str(exc), details) from exc
    return {"ok": True, "channel": channel, "delivery": delivery}


@router.post("/alerts/mute")
async def api_alerts_mute(request: Request) -> dict[str, Any]:
    """Set the mute end time from ``minutes`` or ``until_ms``."""
    _require_owner(request)
    body = await _json_body(request)
    has_minutes = "minutes" in body
    has_until = "until_ms" in body
    if has_minutes == has_until:
        raise ApiError(
            400, "invalid_parameter", "give exactly one of minutes or until_ms"
        )
    service: AlertService = request.app.state.alerts
    now = service.now_ms()
    if has_minutes:
        minutes = body["minutes"]
        if (
            isinstance(minutes, bool)
            or not isinstance(minutes, int | float)
            or not math.isfinite(minutes)
            or minutes <= 0
        ):
            raise ApiError(400, "invalid_parameter", "minutes must be greater than 0")
        until_ms = now + round(float(minutes) * 60_000)
    else:
        until_ms = body["until_ms"]
        if isinstance(until_ms, bool) or not isinstance(until_ms, int) or until_ms <= 0:
            raise ApiError(400, "invalid_parameter", "until_ms must be a positive whole number")
    with _write_con(request) as con:
        repository.set_alert_mute(con, muted_until_ms=until_ms, updated_at_ms=now)
        payload = service.settings_payload(con, now_ms=now)
    return {**payload, "ok": True}


@router.delete("/alerts/mute")
def api_alerts_unmute(request: Request) -> dict[str, Any]:
    """Clear the mute."""
    _require_owner(request)
    service: AlertService = request.app.state.alerts
    now = service.now_ms()
    with _write_con(request) as con:
        repository.set_alert_mute(con, muted_until_ms=None, updated_at_ms=now)
        payload = service.settings_payload(con, now_ms=now)
    return {**payload, "ok": True}


# --------------------------------------------------------------------------------------
# 12. Threshold editor and history replay (v2 Phase 3)
# --------------------------------------------------------------------------------------


def _threshold_manager(request: Request) -> ThresholdManager:
    manager: ThresholdManager = request.app.state.thresholds
    return manager


def _threshold_values_body(body: dict[str, Any]) -> dict[str, Any]:
    values = body.get("values")
    if not isinstance(values, dict) or not values:
        raise ApiError(
            422,
            "invalid_parameter",
            "values must be a non-empty object",
            {"fields": {"values": "must be a non-empty object"}},
        )
    return values


def _threshold_preview_window(body: dict[str, Any]) -> str:
    window = body.get("window", DEFAULT_PREVIEW_WINDOW)
    if not isinstance(window, str) or window not in THRESHOLD_WINDOWS_MS:
        raise ApiError(
            400,
            "invalid_parameter",
            f"unknown window {window!r}",
            {"allowed": list(THRESHOLD_WINDOWS_MS)},
        )
    return window


def _stored_threshold_override(con: sqlite3.Connection, manager: ThresholdManager
                               ) -> dict[str, float | int] | None:
    raw = repository.get_app_setting_json(con, repository.THRESHOLDS_KEY)
    return resolve_override(raw, manager.base_anomaly)


@router.get("/thresholds")
def api_thresholds(request: Request, con: ReadConnection) -> dict[str, Any]:
    """Effective and configured base thresholds, their sources, and validation bounds."""
    _require_owner(request)
    _local_only(request, "the threshold editor")
    manager = _threshold_manager(request)
    override = _stored_threshold_override(con, manager)
    return settings_payload(manager.base_anomaly, manager.base_sources, override)


@router.put("/thresholds")
async def api_thresholds_save(request: Request) -> dict[str, Any]:
    """Validate, store one override row, close open static episodes, and apply live."""
    _require_owner(request)
    body = await _json_body(request)
    proposed = _threshold_values_body(body)
    manager = _threshold_manager(request)
    base_anomaly = manager.base_anomaly
    base_values = values_from_anomaly(base_anomaly)
    with _write_con(request) as con:
        current_override = _stored_threshold_override(con, manager)
        current_values = effective_values(base_values, current_override)
        merged, fields = validate_proposed(proposed, base_values=current_values)
        if fields:
            raise ApiError(
                422,
                "invalid_parameter",
                "one or more threshold values are invalid",
                {"fields": fields},
            )
        changed = merged != current_values
        now = _now_ms()
        closed = repository.apply_thresholds_update(
            con,
            values_json=json.dumps(merged, separators=(",", ":")),
            updated_at_ms=now,
            close_static=changed,
            now_ms=now,
        )
        manager.set_override(merged)
    payload = settings_payload(base_anomaly, manager.base_sources, merged)
    return {**payload, "ok": True, "closed_events": closed}


@router.delete("/thresholds")
def api_thresholds_reset(request: Request) -> dict[str, Any]:
    """Remove the saved override and restore the configured base values."""
    _require_owner(request)
    manager = _threshold_manager(request)
    base_anomaly = manager.base_anomaly
    base_values = values_from_anomaly(base_anomaly)
    with _write_con(request) as con:
        current_override = _stored_threshold_override(con, manager)
        current_values = effective_values(base_values, current_override)
        changed = current_values != base_values
        now = _now_ms()
        closed = repository.apply_thresholds_update(
            con,
            values_json=None,
            updated_at_ms=now,
            close_static=changed,
            now_ms=now,
        )
        manager.set_override(None)
    payload = settings_payload(base_anomaly, manager.base_sources, None)
    return {**payload, "ok": True, "closed_events": closed}


@router.post("/thresholds/preview")
async def api_thresholds_preview(request: Request, con: ReadConnection) -> dict[str, Any]:
    """Replay recorded samples for proposed values; read-only and no detector state change."""
    _require_owner(request)
    _local_only(request, "the threshold editor")
    body = await _json_body(request)
    proposed = _threshold_values_body(body)
    window = _threshold_preview_window(body)
    manager = _threshold_manager(request)
    base_anomaly = manager.base_anomaly
    base_values = values_from_anomaly(base_anomaly)
    current_override = _stored_threshold_override(con, manager)
    current_values = effective_values(base_values, current_override)
    merged, fields = validate_proposed(proposed, base_values=current_values)
    if fields:
        raise ApiError(
            422,
            "invalid_parameter",
            "one or more threshold values are invalid",
            {"fields": fields},
        )
    now = _now_ms()
    span_ms = THRESHOLD_WINDOWS_MS[window]
    from_ms, to_ms = now - span_ms, now
    rows = list(repository.iter_samples(con, from_ms=from_ms, to_ms=to_ms))
    current_config = resolve_anomaly_config(base_anomaly, current_override)
    proposed_config = apply_values(base_anomaly, merged)
    return {
        "window": window,
        "from_ms": from_ms,
        "to_ms": to_ms,
        "sample_count": len(rows),
        "current": {
            "values": current_values,
            "episodes": replay(rows, current_config),
        },
        "proposed": {
            "values": merged,
            "episodes": replay(rows, proposed_config),
        },
    }
