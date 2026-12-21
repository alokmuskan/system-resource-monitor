"""Prometheus text exposition for ``GET /metrics`` (v2 Phase 4, ROADMAP_V2.md §6).

The endpoint is off unless ``[metrics] enabled = true``. Scrapers authenticate with the
``RESMON_METRICS_TOKEN`` bearer token; a browser owner session also works when auth is on.
Labels are bounded on purpose: only ``version`` and fixed metric-group names, never host
names, paths, interface names or process names. An unavailable value is omitted, never
reported as a fake ``0``; ``resmon_metric_available`` carries the reason it is missing.
"""

from __future__ import annotations

import hmac
import math
import os
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from resmon.api.auth import request_mode
from resmon.api.routes import ApiError, collector_state
from resmon.collector.metrics import METRIC_GROUPS
from resmon.storage import repository
from resmon.storage.db import StorageUnavailable, connect_readonly

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
TOKEN_ENV = "RESMON_METRICS_TOKEN"

# (metric name, help text, API sample key, availability group or None)
_SAMPLE_GAUGES: tuple[tuple[str, str, str, str | None], ...] = (
    ("resmon_cpu_percent", "Total CPU utilization in percent.", "cpu_percent", "cpu"),
    ("resmon_memory_used_bytes", "Memory in use in bytes.", "mem_used_bytes", "memory"),
    ("resmon_memory_total_bytes", "Total physical memory in bytes.", "mem_total_bytes", "memory"),
    ("resmon_memory_available_bytes", "Memory available to new work in bytes.",
     "mem_available_bytes", "memory"),
    ("resmon_swap_used_bytes", "Swap in use in bytes.", "swap_used_bytes", "memory"),
    ("resmon_disk_read_bytes_per_second", "Disk read rate in bytes per second.",
     "disk_read_bps", "disk_io"),
    ("resmon_disk_write_bytes_per_second", "Disk write rate in bytes per second.",
     "disk_write_bps", "disk_io"),
    ("resmon_disk_space_used_bytes", "Used space on the monitored volume in bytes.",
     "disk_space_used_bytes", "disk_space"),
    ("resmon_disk_space_total_bytes", "Total space on the monitored volume in bytes.",
     "disk_space_total_bytes", "disk_space"),
    ("resmon_network_sent_bytes_per_second", "Network send rate in bytes per second.",
     "net_sent_bps", "network"),
    ("resmon_network_received_bytes_per_second", "Network receive rate in bytes per second.",
     "net_recv_bps", "network"),
    ("resmon_context_switches_per_second", "Context switches per second.",
     "ctx_switches_ps", None),
    ("resmon_interrupts_per_second", "Hardware interrupts per second.", "interrupts_ps", None),
    ("resmon_syscalls_per_second", "System calls per second.", "syscalls_ps", None),
    ("resmon_process_count", "Number of running processes.", "process_count", None),
)


@dataclass(frozen=True)
class MetricsSnapshot:
    """Everything one scrape reports; ``render`` is pure so output is deterministic."""

    version: str
    latest: Mapping[str, Any] | None
    samples_stored: int | None
    open_events: int | None
    storage_writable: bool
    collector_running: bool
    sample_age_s: float | None


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _fmt(value: Any) -> str | None:
    """Prometheus number text, or ``None`` when there is no usable value."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    number = float(value)
    return repr(number) if math.isfinite(number) else None


def render(snap: MetricsSnapshot) -> str:
    lines: list[str] = []

    def gauge(name: str, help_text: str, samples: list[tuple[str, Any]]) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} gauge")
        for labels, value in samples:
            text = _fmt(value)
            if text is not None:
                lines.append(f"{name}{labels} {text}")

    gauge("resmon_info", "resmon build information.",
          [(f'{{version="{_escape_label(snap.version)}"}}', 1)])

    latest = snap.latest
    availability: Mapping[str, str] = (latest or {}).get("availability") or {}
    group_ok = {g: latest is not None and availability.get(g) == "ok" for g in METRIC_GROUPS}
    for name, help_text, key, group in _SAMPLE_GAUGES:
        value = None
        if latest is not None and (group is None or group_ok[group]):
            value = latest.get(key)
        gauge(name, help_text, [("", value)])

    gauge("resmon_sample_age_seconds", "Seconds since the newest stored sample.",
          [("", snap.sample_age_s)])
    gauge("resmon_collector_running", "1 when the collector is running and current.",
          [("", snap.collector_running)])
    gauge("resmon_storage_writable", "1 when the database is readable and writable.",
          [("", snap.storage_writable)])
    gauge("resmon_anomaly_events_open", "Anomaly episodes that are still open.",
          [("", snap.open_events)])
    gauge("resmon_samples_stored", "Sample rows stored in the database.",
          [("", snap.samples_stored)])
    gauge("resmon_metric_available",
          "1 when the metric group was collected in the newest sample, else 0.",
          [(f'{{metric="{g}"}}', group_ok[g]) for g in METRIC_GROUPS])
    return "\n".join(lines) + "\n"


def token_from_env(environ: Mapping[str, str] | None = None) -> str | None:
    env = os.environ if environ is None else environ
    return env.get(TOKEN_ENV) or None


def _authorized(request: Request) -> bool:
    token: str | None = request.app.state.metrics_token
    header = request.headers.get("authorization")
    if header is not None:
        scheme, _, value = header.partition(" ")
        if scheme.lower() == "bearer":
            # A presented bearer token must match; it never falls back to other rules.
            return bool(token) and hmac.compare_digest(
                value.strip().encode("utf-8"), token.encode("utf-8")
            )
    if request.app.state.auth.enabled:
        return request_mode(request) == "owner"
    return not token


def _snapshot(request: Request) -> MetricsSnapshot:
    config = request.app.state.config
    status = request.app.state.collector
    db_path = config.storage.path
    latest: dict[str, Any] | None = None
    samples: int | None = None
    open_events: int | None = None
    storage_ok = True
    try:
        con = connect_readonly(db_path)
        try:
            latest = repository.latest_sample(con)
            samples = repository.count_samples(con)
            open_events = repository.count_open_events(con)
        finally:
            con.close()
    except (StorageUnavailable, sqlite3.Error):
        storage_ok = False
    now_ms = int(time.time() * 1000)
    last_ts = status.last_sample_ts_ms or (latest["ts_ms"] if latest else None)
    age_ms = None if last_ts is None else max(0, now_ms - last_ts)
    state = collector_state(status, age_ms, config.collector.interval_ms)
    return MetricsSnapshot(
        version=request.app.version,
        latest=latest,
        samples_stored=samples,
        open_events=open_events,
        storage_writable=storage_ok and os.access(db_path, os.W_OK),
        collector_running=state == "running",
        sample_age_s=None if age_ms is None else round(age_ms / 1000, 3),
    )


router = APIRouter()


@router.get("/metrics", include_in_schema=False)
def prometheus_metrics(request: Request) -> Response:
    """Prometheus scrape target; 404 while ``[metrics] enabled`` is false."""
    if not request.app.state.config.metrics.enabled:
        raise ApiError(404, "not_found", "Not Found")
    if not _authorized(request):
        raise ApiError(
            401,
            "unauthorized",
            "metrics token or owner login required",
            headers={"WWW-Authenticate": 'Bearer realm="resmon"'},
        )
    return Response(content=render(_snapshot(request)), media_type=CONTENT_TYPE)
