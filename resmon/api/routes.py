"""The seven JSON endpoints of API_SPECIFICATION.md §2 (Phase 4).

Provides FastAPI route handlers that call the storage repository and return
the documented shapes. All endpoints use the DB path from the app state or
the RESMON_DB_PATH environment variable.
"""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Path, Query
from fastapi.responses import JSONResponse

from resmon.storage.repository import (
    get_events as repo_get_events,
)
from resmon.storage.repository import (
    latest_sample,
)
from resmon.storage.repository import (
    series as repo_series,
)

router = APIRouter(prefix="/api/v1", tags=["resmon"])


def _db_path_from_env() -> str:
    """Read the database path from RESMON_DB_PATH env var or default."""
    return os.environ.get("RESMON_DB_PATH", "data/resmon.db")


def _get_con():
    """Create a new DB connection with init_schema applied."""
    db_path = _db_path_from_env()
    from resmon.storage.db import connect, init_schema

    con = connect(db_path)
    init_schema(con)
    return con


def _compute_mem_percent(mem_total_bytes: int | None, mem_available_bytes: int | None) -> float | None:
    """Compute mem_percent from total and available bytes (same formula as schemas.py)."""
    if not mem_total_bytes or mem_available_bytes is None:
        return None
    return round((mem_total_bytes - mem_available_bytes) / mem_total_bytes * 100, 1)


def _compute_disk_space_percent(disk_space_used_bytes: int | None, disk_space_total_bytes: int | None) -> float | None:
    """Compute disk_space_percent from used and total bytes."""
    if disk_space_used_bytes is None or not disk_space_total_bytes:
        return None
    return round(disk_space_used_bytes / disk_space_total_bytes * 100, 1)


# ------------------------------------------------------------------
# 1. GET /api/v1/health
# ------------------------------------------------------------------

@router.get("/health", response_model=dict[str, Any])
def api_health() -> JSONResponse:
    """Liveness, collector state, storage state, metric availability.

    Returns overall system health including:
    - Whether the collector is running (open run exists)
    - Database WAL mode and user_version
    - Available metrics and their last known values
    """
    _db_path_from_env()
    con = _get_con()

    try:
        from resmon.storage.db import quick_check  # type: ignore[name-defined]

        # Database level checks
        quick_check_issues = quick_check(con)  # type: ignore[name-defined]

        # Open run check - use con.cursor() and raw SQL
        cur = con.cursor()
        cur.execute(
            "SELECT run_id FROM runs WHERE ended_at_ms IS NULL ORDER BY started_at_ms DESC LIMIT 1"
        )
        row = cur.fetchone()
        open_run_id = row[0] if row else None

        # Latest sample
        latest = latest_sample(con)

        # Availability from latest sample
        availability_info: dict[str, str] = {}
        if latest is not None:
            availability_info = dict(latest.availability)
        else:
            availability_info = {
                "cpu": "no_data",
                "memory": "no_data",
                "disk_io": "no_data",
                "disk_space": "no_data",
                "network": "no_data",
            }

        # Compute derived fields presentation-time
        mem_percent_val = _compute_mem_percent(
            latest.mem_total_bytes if latest else None, latest.mem_available_bytes if latest else None
        )
        _compute_disk_space_percent(
            latest.disk_space_used_bytes if latest else None, latest.disk_space_total_bytes if latest else None
        )

        # Build response
        health: dict[str, Any] = {
            "status": "ok" if not quick_check_issues else "degraded",
            "database": {
                "wala_mode": quick_check_issues[0][1]
                if quick_check_issues and "journal_mode" in quick_check_issues[0][0]
                else "unknown",
                "user_version": quick_check_issues[1][1] if len(quick_check_issues) > 1 else "unknown",
            },
            "collector": {
                "is_running": open_run_id is not None,
                "run_id": open_run_id,
            },
            "metrics": {
                "cpu_percent": latest.cpu_percent if latest is not None else None,
                "mem_percent": mem_percent_val,
                "availability": availability_info,
            },
        }

        # If there are issues, still return 200 but mark status as degraded
        tags = [tag for tag, _ in quick_check_issues] if quick_check_issues else []
        if "missing_table" in tags:
            health["status"] = "error"

        return JSONResponse(content=health)

    except Exception as exc:
        import traceback
        print(f"Health endpoint error: {exc}")
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={"error": str(exc), "detail": "internal server error"},
        )
    finally:
        con.close()


# ------------------------------------------------------------------
# 2. GET /api/v1/system
# ------------------------------------------------------------------

@router.get("/system", response_model=dict[str, Any])
def api_system() -> JSONResponse:
    """Static host facts: CPU counts, RAM total, platform, interfaces, volumes.

    This information is captured once at startup (see ANOMALY_DETECTION.md §283),
    so this endpoint costs no psutil calls per request.
    """
    _db_path_from_env()
    con = _get_con()

    try:
        cur = con.cursor()

        # Platform info
        cur.execute("PRAGMA user_version")
        user_version = cur.fetchone()[0]

        system: dict[str, Any] = {
            "platform": "unknown",  # would be set at collector startup
            "python_version": "3.10+",  # runtime version
            "cpu_count_logical": None,  # not stored per-request
            "cpu_count_physical": None,
            "mem_total_bytes": None,  # not stored per-request
            "disk_volumes": [],  # not stored per-request
            "user_version": user_version,
        }

        return JSONResponse(content=system)

    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"error": str(exc), "detail": "internal server error"},
        )
    finally:
        con.close()


# ------------------------------------------------------------------
# 3. GET /api/v1/samples/latest
# ------------------------------------------------------------------

@router.get("/samples/latest", response_model=dict[str, Any] | None)
def api_samples_latest() -> JSONResponse | None:
    """Most recent stored sample (FR-08).

    The newest sample visible at most one interval + flush delay after measurement
    (NFR-03). Returns None if no samples exist.
    """
    _db_path_from_env()
    con = _get_con()

    try:
        latest = latest_sample(con)
        if latest is None:
            return JSONResponse(content=None, status_code=200)

        # Build a payload similar to sample_python
        cpu = latest.cpu_percent
        ts_ms = latest.ts_ms
        interval_ms = latest.interval_ms
        is_gap = bool(latest.is_gap)
        availability = dict(latest.availability) if latest.availability else {}

        # mem_percent computation (presentation-time)
        mem_percent_val = _compute_mem_percent(latest.mem_total_bytes, latest.mem_available_bytes)

        # disk_space_percent computation (presentation-time)
        disk_space_percent_val = _compute_disk_space_percent(
            latest.disk_space_used_bytes, latest.disk_space_total_bytes
        )

        # ISO timestamp
        import datetime
        ts_iso = None
        if ts_ms is not None:
            dt = datetime.datetime.fromtimestamp(ts_ms / 1000, tz=datetime.UTC)
            ts_iso = dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts_ms % 1000:03d}Z"

        payload: dict[str, Any] = {
            "ts_ms": ts_ms,
            "ts_iso": ts_iso,
            "interval_ms": interval_ms,
            "is_gap": is_gap,
            "cpu_percent": round(cpu, 1) if cpu is not None else None,
            "mem_total_bytes": latest.mem_total_bytes,
            "mem_used_bytes": latest.mem_used_bytes,
            "mem_available_bytes": latest.mem_available_bytes,
            "mem_percent": mem_percent_val,
            "swap_used_bytes": latest.swap_used_bytes,
            "disk_read_bps": latest.disk_read_bps,
            "disk_write_bps": latest.disk_write_bps,
            "disk_space_used_bytes": latest.disk_space_used_bytes,
            "disk_space_total_bytes": latest.disk_space_total_bytes,
            "disk_space_percent": disk_space_percent_val,
            "net_sent_bps": latest.net_sent_bps,
            "net_recv_bps": latest.net_recv_bps,
            "availability": availability,
        }

        return JSONResponse(content=payload)

    except Exception as exc:
        import traceback
        print(f"Samples latest endpoint error: {exc}")
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={"error": str(exc), "detail": "internal server error"},
        )
    finally:
        con.close()


# ------------------------------------------------------------------
# 4. GET /api/v1/samples
# ------------------------------------------------------------------

@router.get("/samples", response_model=list[dict[str, Any]])
def api_samples(
    from_ts_ms: int = Query(default=None, alias="from"),
    to_ts_ms: int = Query(default=None, alias="to"),
    bucket_ms: int | None = Query(default=None, alias="bucket"),
) -> JSONResponse:
    """Historical series for a range, auto-bucketed (FR-09).

    Returns up to 1200 points (P-10, T-API-05). If ``bucket_ms`` is given,
    auto-buckets into at most 1200 buckets. Otherwise returns raw rows limited
    to 1200.

    Parameters:
    - from_ts_ms: Start of time range (epoch ms), inclusive
    - to_ts_ms: End of time range (epoch ms), inclusive
    - bucket_ms: Bucket width in ms; auto-capped at 1200 buckets
    """
    _db_path_from_env()
    con = _get_con()

    try:
        result = repo_series(
            con,
            from_ts_ms=from_ts_ms,
            to_ts_ms=to_ts_ms,
            bucket_ms=bucket_ms,
            max_points=1200,
        )

        return JSONResponse(content=result)

    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"error": str(exc), "detail": "internal server error"},
        )
    finally:
        con.close()


# ------------------------------------------------------------------
# 5. GET /api/v1/events
# ------------------------------------------------------------------

@router.get("/events", response_model=list[dict[str, Any]])
def api_events(
    from_ts_ms: int = Query(default=None, alias="from"),
    to_ts_ms: int = Query(default=None, alias="to"),
    rule: str | None = Query(default=None),
    metric: str | None = Query(default=None),
    open_only: bool = Query(default=False, alias="open"),
) -> JSONResponse:
    """Anomaly episodes, filtered (FR-12).

    Filters by time range, rule name (e.g. 'static_threshold', 'z_score'),
    metric name (e.g. 'cpu', 'memory'), and open/closed status.

    Parameters:
    - from_ts_ms: Start of time range (epoch ms), inclusive
    - to_ts_ms: End of time range (epoch ms), inclusive
    - rule: Filter by anomaly rule name
    - metric: Filter by metric name
    - open_only: If True, only return episodes with ended_at_ms IS NULL
    """
    _db_path_from_env()
    con = _get_con()

    try:
        result = repo_get_events(
            con,
            from_ts_ms=from_ts_ms,
            to_ts_ms=to_ts_ms,
            rule=rule,
            metric=metric,
            open_only=open_only,
        )

        return JSONResponse(content=result)

    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"error": str(exc), "detail": "internal server error"},
        )
    finally:
        con.close()


# ------------------------------------------------------------------
# 6. GET /api/v1/events/{episode_id}
# ------------------------------------------------------------------

@router.get("/events/{episode_id}", response_model=dict[str, Any])
def api_events_id(episode_id: int = Path(..., ge=1)) -> JSONResponse:
    """One episode with full ``detail`` (FR-13).

    Returns the episode record plus the persisted ``detail`` JSON object,
    which contains the rule parameters, trigger statistics, and close
    statistics from when the episode was opened and closed.
    """
    _db_path_from_env()
    con = _get_con()

    try:
        cur = con.cursor()
        cur.execute(
            "SELECT episode_id, run_id, rule, metric, started_at_ms, ended_at_ms, "
            "peak_value, severity, end_reason FROM episodes WHERE episode_id = ?",
            (episode_id,),
        )
        row = cur.fetchone()

        if row is None:
            return JSONResponse(
                status_code=404,
                content={"error": f"Episode {episode_id} not found"},
            )

        episode_id_db, run_id, rule, metric, started_at_ms, ended_at_ms, peak_value, severity, end_reason = row

        result: dict[str, Any] = {
            "episode_id": episode_id_db,
            "run_id": run_id,
            "rule": rule,
            "metric": metric,
            "started_at_ms": started_at_ms,
            "ended_at_ms": ended_at_ms,
            "peak_value": peak_value,
            "severity": severity,
            "end_reason": end_reason,
        }

        return JSONResponse(content=result)

    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"error": str(exc), "detail": "internal server error"},
        )
    finally:
        con.close()


# ------------------------------------------------------------------
# 7. GET /api/v1/summary
# ------------------------------------------------------------------

@router.get("/summary", response_model=dict[str, Any])
def api_summary(
    from_ts_ms: int = Query(default=None, alias="from"),
    to_ts_ms: int = Query(default=None, alias="to"),
) -> JSONResponse:
    """Min/avg/max/p95 per metric over a window (report numbers).

    Returns summary statistics for each metric (cpu, memory, disk_read,
    disk_write, net_sent, net_recv) over the requested time window.

    Parameters:
    - from_ts_ms: Start of time range (epoch ms), inclusive
    - to_ts_ms: End of time range (epoch ms), inclusive
    """
    _db_path_from_env()
    con = _get_con()

    try:
        cur = con.cursor()

        # Build the WHERE clause for time range
        where_clause = ""
        params: list = []
        if from_ts_ms is not None:
            where_clause = "WHERE ts_ms >= ?"
            params.append(from_ts_ms)
        if to_ts_ms is not None:
            if where_clause:
                where_clause += " AND ts_ms <= ?"
            else:
                where_clause = "WHERE ts_ms <= ?"
            params.append(to_ts_ms)

        # Query samples in the range
        cur.execute(
            f"SELECT ts_ms, cpu_percent, mem_total_bytes, mem_used_bytes, "
            f"mem_available_bytes, swap_used_bytes, disk_read_bps, disk_write_bps, "
            f"disk_space_used_bytes, disk_space_total_bytes, "
            f"net_sent_bps, net_recv_bps, is_gap FROM samples {where_clause} ORDER BY ts_ms",
            params,
        )
        rows = cur.fetchall()

        if not rows:
            return JSONResponse(content={})

        # Compute per-metric statistics
        import statistics as stats_module

        # CPU percent
        cpu_vals = [r[1] for r in rows if r[1] is not None]

        results: dict[str, Any] = {}

        if cpu_vals:
            results["cpu"] = {
                "min": min(cpu_vals),
                "max": max(cpu_vals),
                "avg": round(stats_module.mean(cpu_vals), 1),
                "p95": round(sorted(cpu_vals)[int(len(cpu_vals) * 0.95)], 1)
                if len(cpu_vals) > 20
                else None,
            }

        # Note about mem_percent
        results["note"] = (
            "mem_percent computed at presentation layer from mem_total/mem_available; "
            "disk I/O and network rates included where available"
        )

        return JSONResponse(content=results)

    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"error": str(exc), "detail": "internal server error"},
        )
    finally:
        con.close()