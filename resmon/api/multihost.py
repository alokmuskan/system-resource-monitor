"""Multi-host routes (v2 Phase 10): agent ingestion and host management.

``POST /api/v1/ingest`` authenticates with a host token, always, even when owner login is off, and is therefore
exempt from the owner/CSRF gate in ``app.py``. Host management follows the normal rules: open in trusted local mode,
owner session plus CSRF when auth is on, fictional sample data for demo guests.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import sqlite3
import time
from typing import Any

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from resmon import ingest
from resmon.api.auth import request_mode
from resmon.api.routes import ApiError
from resmon.config import Config
from resmon.hosts import LOCAL_HOST_ID, Host, HostError, HostRegistry, UnknownHost
from resmon.storage import repository
from resmon.storage.db import StorageUnavailable, connect, connect_readonly

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1")

INGEST_PATH = "/api/v1/ingest"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _registry(request: Request) -> HostRegistry:
    return request.app.state.hosts


def _config(request: Request) -> Config:
    return request.app.state.config


# ------------------------------------------------------------------------------ ingest


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


async def _limited_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > ingest.MAX_BODY_BYTES:
        raise ApiError(413, "payload_too_large", f"batch over {ingest.MAX_BODY_BYTES} bytes")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > ingest.MAX_BODY_BYTES:
            raise ApiError(413, "payload_too_large", f"batch over {ingest.MAX_BODY_BYTES} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def _write_batch(request: Request, host: Host, batch: ingest.Batch, now_ms: int) -> dict[str, Any]:
    config = _config(request)
    settings: dict[str, str] = {}
    if batch.system is not None:
        settings[ingest.SYSTEM_KEY] = json.dumps(batch.system, separators=(",", ":"))
    if batch.thresholds is not None:
        # Stored as the host's threshold override, so /health, reports and replay show the
        # agent's own effective limits (ROADMAP_V2 §12.2: display what the host reports).
        settings[repository.THRESHOLDS_KEY] = json.dumps(batch.thresholds, separators=(",", ":"))
    con = connect(host.db_path)
    try:
        result = repository.ingest_batch(con, samples=batch.samples, events=batch.events,
                                         runs=batch.runs, settings=settings, now_ms=now_ms)
        _maybe_prune(request, host, con, config, now_ms)
    finally:
        con.close()
    _registry(request).touch(host.id, now_ms=now_ms)
    return result


def _maybe_prune(request: Request, host: Host, con: sqlite3.Connection, config: Config,
                 now_ms: int) -> None:
    """Host databases follow the server's retention, at most once per prune interval each."""
    interval_ms = config.storage.prune_interval_s * 1000
    last: dict[str, int] = request.app.state.host_pruned_at
    if interval_ms <= 0 or now_ms - last.get(host.id, 0) < interval_ms:
        return
    last[host.id] = now_ms
    retention = config.storage.retention_days
    removed = repository.prune(con, samples_days=retention.samples, events_days=retention.events,
                               runs_days=retention.runs, now_ms=now_ms)
    if any(removed.values()):
        log.info("pruned host %s: %s", host.id, removed)


@router.post("/ingest", include_in_schema=True)
async def api_ingest(request: Request) -> dict[str, Any]:
    """Accept one agent batch: samples, event upserts, runs, system facts and thresholds."""
    token = _bearer(request)
    if token is None:
        raise ApiError(401, "unauthorized", "host token required (Authorization: Bearer ...)",
                       headers={"WWW-Authenticate": "Bearer"})
    registry = _registry(request)
    host = await run_in_threadpool(registry.authenticate, token)
    if host is None:
        raise ApiError(401, "unauthorized", "unknown or revoked host token",
                       headers={"WWW-Authenticate": "Bearer"})
    raw = await _limited_body(request)
    try:
        body = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ApiError(400, "invalid_json", "body must be JSON") from None
    now = _now_ms()
    try:
        batch = ingest.parse_batch(body, now_ms=now, base_anomaly=_config(request).anomaly)
    except ingest.IngestError as exc:
        raise ApiError(422, "invalid_payload", str(exc), {"path": exc.path}) from None
    if batch.host_id != host.id:
        raise ApiError(403, "forbidden", "this token belongs to another host")
    try:
        result = await run_in_threadpool(_write_batch, request, host, batch, now)
    except sqlite3.Error as exc:
        log.warning("ingest for %s failed: %s", host.id, type(exc).__name__)
        raise ApiError(503, "storage_unavailable", "host database is busy; retry") from None
    return {"host_id": host.id, **result}


# ------------------------------------------------------------------------------ hosts


def _host_entry(host: Host, now_ms: int) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": host.id, "name": host.name, "kind": "local" if host.is_local else "agent",
        "created_at_ms": host.created_at_ms, "last_seen_ms": host.last_seen_ms,
        "last_sample_ts_ms": None, "sample_count": 0, "interval_ms": None,
        "db_size_bytes": 0, "status": "waiting",
    }
    for suffix in ("", "-wal"):
        path = host.db_path.with_name(host.db_path.name + suffix)
        if path.exists():
            entry["db_size_bytes"] += path.stat().st_size
    try:
        con = connect_readonly(host.db_path)
    except StorageUnavailable:
        entry["status"] = "unavailable"
        return entry
    try:
        latest = repository.latest_sample(con)
        entry["sample_count"] = repository.count_samples(con)
        reported = repository.get_app_setting_json(con, ingest.SYSTEM_KEY)
    except sqlite3.Error:
        entry["status"] = "unavailable"
        return entry
    finally:
        con.close()
    if isinstance(reported, dict) and isinstance(reported.get("host"), str):
        entry["reported_host"] = reported["host"][:255]
    if latest is not None:
        entry["last_sample_ts_ms"] = latest["ts_ms"]
        entry["interval_ms"] = latest["interval_ms"]
        stale_after = max(3 * int(latest["interval_ms"]), 5000)
        entry["status"] = "ok" if now_ms - latest["ts_ms"] <= stale_after else "stale"
    return entry


def _is_loopback(address: str | None) -> bool:
    if address in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(address or "").is_loopback
    except ValueError:
        return False


def _require_manage(request: Request) -> None:
    """Owner session (+ CSRF, checked by the gate) with auth on; loopback clients only with auth off.

    Host tokens grant write access, so even the trusted auth-off mode does not mint them for
    other machines: use ``resmon host add`` on the server, or turn owner login on.
    """
    mode = request_mode(request)
    if mode in ("demo", "locked"):
        raise ApiError(401, "unauthorized", "login required to manage hosts")
    if not request.app.state.auth.enabled:
        client = request.client.host if request.client else None
        if not _is_loopback(client):
            raise ApiError(403, "forbidden", "with owner login off, hosts can only be managed "
                                             "from this computer or with `resmon host`")


@router.get("/hosts")
def api_hosts(request: Request) -> dict[str, Any]:
    """Every host with freshness and size. Demo guests get only the fictional sample host."""
    mode = request_mode(request)
    if mode == "locked":
        raise ApiError(401, "unauthorized", "login required")
    if mode == "demo":
        return {"hosts": [request.app.state.demo.host_entry()]}
    now = _now_ms()
    return {"hosts": [_host_entry(host, now) for host in _registry(request).all_hosts()]}


@router.post("/hosts", status_code=201)
async def api_hosts_add(request: Request) -> dict[str, Any]:
    """Register a host. The token is in this response only; store it on the agent."""
    _require_manage(request)
    try:
        body = json.loads(await _limited_body(request) or b"{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ApiError(400, "invalid_json", "body must be JSON") from None
    if not isinstance(body, dict) or not isinstance(body.get("id"), str):
        raise ApiError(422, "invalid_payload", "body must be {\"id\": \"...\", \"name\": \"...\"}")
    name = body.get("name")
    if name is not None and not isinstance(name, str):
        raise ApiError(422, "invalid_payload", "name must be text")
    try:
        host, token = await run_in_threadpool(_registry(request).add, body["id"], name,
                                              now_ms=_now_ms())
    except HostError as exc:
        status = 409 if "already exists" in str(exc) else 422
        raise ApiError(status, "conflict" if status == 409 else "invalid_payload", str(exc)) from None
    log.info("host %s added", host.id)  # never the token
    return {"host": _host_entry(host, _now_ms()), "token": token,
            "note": "Store this token on the agent now; it is not shown again."}


@router.delete("/hosts/{host_id}")
def api_hosts_remove(request: Request, host_id: str) -> dict[str, Any]:
    """Revoke a host's token and retire its database file (renamed, not deleted)."""
    _require_manage(request)
    if host_id == LOCAL_HOST_ID:
        raise ApiError(400, "invalid_parameter", "the local host cannot be removed")
    try:
        retired = _registry(request).remove(host_id, now_ms=_now_ms())
    except HostError as exc:
        raise ApiError(422, "invalid_parameter", str(exc)) from None
    except UnknownHost:
        raise ApiError(404, "not_found", f"unknown host {host_id!r}") from None
    except OSError:
        raise ApiError(409, "conflict", "the host database is in use; retry in a moment") from None
    log.info("host %s removed", host_id)
    return {"removed": host_id, "retired_db": retired.name if retired else None}
