"""Every SQL statement of the application (SYSTEM_ARCHITECTURE.md §2, DATABASE_DESIGN.md §5-§7).

The collector and the API never build SQL themselves; they call these functions. All parameters
are bound, never interpolated. Percentages are derived here at read time and never stored
(D-013): ``mem_percent`` is computed from (averaged) bytes so percent and bytes always agree.
"""

from __future__ import annotations

import ast
import json
import logging
import math
import sqlite3
from collections.abc import Iterator
from typing import Any

from resmon.api.schemas import disk_space_percent, iso_from_ms, mem_percent
from resmon.collector.metrics import Reading

DAY_MS = 86_400_000
PRUNE_CHUNK = 20_000
DETAIL_MAX_BYTES = 4096

log = logging.getLogger("resmon.storage")

METRICS: tuple[str, ...] = ("cpu", "memory", "disk_read", "disk_write", "net_sent", "net_recv")
RULES: tuple[str, ...] = ("static_threshold", "zscore")

_SAMPLE_COLUMNS = (
    "ts_ms, interval_ms, is_gap, cpu_percent, mem_total_bytes, mem_used_bytes, "
    "mem_available_bytes, swap_used_bytes, disk_read_bps, disk_write_bps, "
    "disk_space_used_bytes, disk_space_total_bytes, net_sent_bps, net_recv_bps, availability_text, "
    "cpu_per_core, ctx_switches_ps, interrupts_ps, soft_interrupts_ps, syscalls_ps, "
    "process_count"
)


def _parse_availability(text: str | None) -> dict[str, str]:
    """JSON (current) or a Python ``repr`` (rows written by the prototype)."""
    if not text:
        return {}
    try:
        value = json.loads(text)
    except ValueError:
        try:
            value = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            return {}
    return {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else {}


def _round1(value: float | None) -> float | None:
    return None if value is None else round(float(value), 1)


# --------------------------------------------------------------------------------------
# Samples
# --------------------------------------------------------------------------------------


_SAMPLE_INSERT_SQL = """
    INSERT INTO samples (
        ts_ms, interval_ms, cpu_percent, mem_total_bytes, mem_used_bytes,
        mem_available_bytes, swap_used_bytes, disk_read_bps, disk_write_bps,
        disk_space_used_bytes, disk_space_total_bytes, net_sent_bps, net_recv_bps,
        is_gap, availability_text, cpu_per_core, ctx_switches_ps, interrupts_ps,
        soft_interrupts_ps, syscalls_ps, process_count)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _sample_params(reading: Reading) -> tuple[Any, ...]:
    return (
        reading.ts_ms,
        reading.interval_ms,
        reading.cpu_percent,
        reading.mem_total_bytes,
        reading.mem_used_bytes,
        reading.mem_available_bytes,
        reading.swap_used_bytes,
        reading.disk_read_bps,
        reading.disk_write_bps,
        reading.disk_space_used_bytes,
        reading.disk_space_total_bytes,
        reading.net_sent_bps,
        reading.net_recv_bps,
        1 if reading.is_gap else 0,
        json.dumps(dict(reading.availability), separators=(",", ":")),
        encode_cores(reading.cpu_per_core),
        reading.ctx_switches_ps,
        reading.interrupts_ps,
        reading.soft_interrupts_ps,
        reading.syscalls_ps,
        reading.process_count,
    )


def insert_sample(con: sqlite3.Connection, reading: Reading) -> None:
    """One row per tick (§5.1). A duplicate ``ts_ms`` raises ``IntegrityError`` (E-08)."""
    con.execute(_SAMPLE_INSERT_SQL, _sample_params(reading))


def _sample_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    (ts_ms, interval_ms, is_gap, cpu, mem_total, mem_used, mem_avail, swap_used, disk_read,
     disk_write, space_used, space_total, net_sent, net_recv, avail_text, cores_blob, ctx, intr,
     soft, sysc, processes) = row
    return {
        "ts_ms": ts_ms,
        "ts_iso": iso_from_ms(ts_ms),
        "interval_ms": interval_ms,
        "is_gap": bool(is_gap),
        "cpu_percent": _round1(cpu),
        "mem_total_bytes": mem_total,
        "mem_used_bytes": mem_used,
        "mem_available_bytes": mem_avail,
        "mem_percent": mem_percent(mem_total, mem_avail),
        "swap_used_bytes": swap_used,
        "disk_read_bps": disk_read,
        "disk_write_bps": disk_write,
        "disk_space_used_bytes": space_used,
        "disk_space_total_bytes": space_total,
        "disk_space_percent": disk_space_percent(space_used, space_total),
        "net_sent_bps": net_sent,
        "net_recv_bps": net_recv,
        "availability": _parse_availability(avail_text),
        "cpu_per_core": decode_cores(cores_blob),
        "ctx_switches_ps": ctx,
        "interrupts_ps": intr,
        "soft_interrupts_ps": soft,
        "syscalls_ps": sysc,
        "process_count": processes,
    }


def encode_cores(values: tuple[float, ...] | list[float] | None) -> bytes | None:
    """Per-core CPU as one unsigned byte per logical CPU (whole percent, 0-100).

    Measured (docs/evidence/measurements.md): JSON text cost ~70 B/row on 12 cores and pushed
    7 days at 1 s past the 150 MiB budget of NFR-06; 12 bytes keeps it inside, and 1 % resolution
    is finer than any heatmap cell can show.
    """
    if values is None:
        return None
    return bytes(min(100, max(0, round(v))) for v in values)


def decode_cores(blob: bytes | None) -> list[float] | None:
    return None if not blob else [float(b) for b in blob]


def latest_sample(con: sqlite3.Connection) -> dict[str, Any] | None:
    """The API ``Sample`` for the newest row (§6.1), or ``None`` when the table is empty."""
    row = con.execute(
        f"SELECT {_SAMPLE_COLUMNS} FROM samples ORDER BY ts_ms DESC LIMIT 1"
    ).fetchone()
    return None if row is None else _sample_from_row(row)


def last_sample_ts(con: sqlite3.Connection) -> int | None:
    row = con.execute("SELECT MAX(ts_ms) FROM samples").fetchone()
    return None if row is None else row[0]


def oldest_sample_ts(con: sqlite3.Connection) -> int | None:
    row = con.execute("SELECT MIN(ts_ms) FROM samples").fetchone()
    return None if row is None else row[0]


def choose_bucket_ms(
    from_ms: int, to_ms: int, *, interval_ms: int, max_points: int, requested: int | None
) -> int:
    """Normative bucket selection (§6.3): never finer than the interval, never > max_points."""
    range_ms = max(1, to_ms - from_ms)
    return max(1, interval_ms, requested or 0, math.ceil(range_ms / max_points))


def series(
    con: sqlite3.Connection, *, from_ms: int, to_ms: int, bucket_ms: int
) -> list[dict[str, Any]]:
    """Bucketed range (§6.3), ascending. ``AVG`` ignores NULL, so a missing metric stays NULL."""
    rows = con.execute(
        """
        SELECT (ts_ms / :bucket) * :bucket AS bucket_start,
               AVG(cpu_percent), AVG(mem_total_bytes), AVG(mem_used_bytes),
               AVG(mem_available_bytes), AVG(disk_read_bps), AVG(disk_write_bps),
               AVG(net_sent_bps), AVG(net_recv_bps), MAX(is_gap), COUNT(*),
               AVG(ctx_switches_ps), AVG(interrupts_ps), AVG(soft_interrupts_ps),
               AVG(syscalls_ps), AVG(process_count)
          FROM samples
         WHERE ts_ms BETWEEN :from_ms AND :to_ms
         GROUP BY bucket_start
         ORDER BY bucket_start ASC
        """,
        {"bucket": bucket_ms, "from_ms": from_ms, "to_ms": to_ms},
    ).fetchall()
    points: list[dict[str, Any]] = []
    for (start, cpu, mem_total, mem_used, mem_avail, disk_read, disk_write, net_sent, net_recv,
         any_gap, count, ctx, intr, soft, sysc, processes) in rows:
        mem_total_i = None if mem_total is None else round(mem_total)
        mem_avail_i = None if mem_avail is None else round(mem_avail)
        points.append(
            {
                "ts_ms": start,
                "ts_iso": iso_from_ms(start),
                "sample_count": count,
                "any_gap": bool(any_gap),
                "cpu_percent": _round1(cpu),
                "mem_total_bytes": mem_total_i,
                "mem_used_bytes": None if mem_used is None else round(mem_used),
                "mem_available_bytes": mem_avail_i,
                "mem_percent": mem_percent(mem_total_i, mem_avail_i),
                "disk_read_bps": disk_read,
                "disk_write_bps": disk_write,
                "net_sent_bps": net_sent,
                "net_recv_bps": net_recv,
                "ctx_switches_ps": ctx,
                "interrupts_ps": intr,
                "soft_interrupts_ps": soft,
                "syscalls_ps": sysc,
                "process_count": None if processes is None else round(processes),
            }
        )
    return points


def core_heatmap(
    con: sqlite3.Connection, *, from_ms: int, to_ms: int, columns: int = 120
) -> dict[str, Any]:
    """Per-core CPU over a range as a ``cores x columns`` matrix of bucket averages.

    The per-core vector is stored as a byte string, so it cannot be averaged in SQL; rows are streamed
    and averaged here. ``None`` cells mean no sample in that bucket (drawn empty, never as 0 %).
    """
    span = max(1, to_ms - from_ms)
    bucket = max(1, math.ceil(span / columns))
    sums: dict[int, list[float]] = {}
    counts: dict[int, int] = {}
    cores = 0
    cur = con.execute(
        "SELECT ts_ms, cpu_per_core FROM samples WHERE ts_ms BETWEEN ? AND ? "
        "AND cpu_per_core IS NOT NULL ORDER BY ts_ms",
        (from_ms, to_ms),
    )
    for ts_ms, blob in cur:
        values = decode_cores(blob)
        if not values:
            continue
        cores = max(cores, len(values))
        index = min(columns - 1, (ts_ms - from_ms) // bucket)
        acc = sums.setdefault(index, [0.0] * len(values))
        if len(acc) < len(values):
            acc.extend([0.0] * (len(values) - len(acc)))
        for i, v in enumerate(values):
            acc[i] += v
        counts[index] = counts.get(index, 0) + 1
    matrix: list[list[float | None]] = [[None] * columns for _ in range(cores)]
    for index, acc in sums.items():
        for core in range(min(cores, len(acc))):
            matrix[core][index] = round(acc[core] / counts[index], 1)
    return {
        "from_ms": from_ms,
        "to_ms": to_ms,
        "bucket_ms": bucket,
        "columns": columns,
        "cores": cores,
        "matrix": matrix,
        "column_samples": [counts.get(i, 0) for i in range(columns)],
    }


def recent_metric_rows(con: sqlite3.Connection, limit: int) -> list[dict[str, Any]]:
    """The newest ``limit`` rows, oldest first, for seeding z-score windows at startup (§6.2)."""
    rows = con.execute(
        f"SELECT {_SAMPLE_COLUMNS} FROM samples ORDER BY ts_ms DESC LIMIT ?", (limit,)
    ).fetchall()
    return [_sample_from_row(row) for row in reversed(rows)]


def iter_samples(
    con: sqlite3.Connection, *, from_ms: int, to_ms: int, batch: int = 2000
) -> Iterator[dict[str, Any]]:
    """Raw rows of a range, ascending, fetched in batches so an export never loads it all."""
    cur = con.execute(
        f"SELECT {_SAMPLE_COLUMNS} FROM samples WHERE ts_ms BETWEEN ? AND ? ORDER BY ts_ms ASC",
        (from_ms, to_ms),
    )
    while rows := cur.fetchmany(batch):
        for row in rows:
            yield _sample_from_row(row)


# --------------------------------------------------------------------------------------
# Collector runs (§5.4)
# --------------------------------------------------------------------------------------


def open_run(
    con: sqlite3.Connection,
    *,
    started_at_ms: int,
    host: str,
    platform: str,
    python_version: str,
    psutil_version: str,
    app_version: str,
    sample_interval_ms: int,
) -> int:
    with con:
        cur = con.execute(
            """
            INSERT INTO collector_runs (started_at_ms, host, platform, python_version,
                                        psutil_version, app_version, sample_interval_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (started_at_ms, host, platform, python_version, psutil_version, app_version,
             sample_interval_ms),
        )
    return int(cur.lastrowid)


def close_run(con: sqlite3.Connection, run_id: int, *, ended_at_ms: int, exit_reason: str) -> None:
    with con:
        con.execute(
            "UPDATE collector_runs SET ended_at_ms = MAX(?, started_at_ms), exit_reason = ? "
            "WHERE id = ? AND ended_at_ms IS NULL",
            (ended_at_ms, exit_reason, run_id),
        )


def repair_orphans(con: sqlite3.Connection) -> tuple[int, int]:
    """FR-21 / E-10: close runs and episodes left open by a crash, at the last stored sample."""
    with con:
        runs = con.execute(
            """
            UPDATE collector_runs
               SET ended_at_ms = MAX(started_at_ms,
                                     COALESCE((SELECT MAX(ts_ms) FROM samples), started_at_ms)),
                   exit_reason = 'shutdown_unknown'
             WHERE ended_at_ms IS NULL
            """
        ).rowcount
        events = con.execute(
            """
            UPDATE anomaly_events
               SET ended_at_ms = MAX(started_at_ms,
                                     COALESCE((SELECT MAX(ts_ms) FROM samples), started_at_ms)),
                   end_reason = 'shutdown_unknown'
             WHERE ended_at_ms IS NULL
            """
        ).rowcount
    return runs, events


def current_run(con: sqlite3.Connection) -> dict[str, Any] | None:
    row = con.execute(
        "SELECT id, started_at_ms, host, platform, python_version, psutil_version, app_version, "
        "sample_interval_ms FROM collector_runs WHERE ended_at_ms IS NULL "
        "ORDER BY started_at_ms DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    keys = ("id", "started_at_ms", "host", "platform", "python_version", "psutil_version",
            "app_version", "sample_interval_ms")
    return dict(zip(keys, row, strict=True))


# --------------------------------------------------------------------------------------
# Anomaly events (§5.2, §5.3, §6.4)
# --------------------------------------------------------------------------------------


def encode_detail(detail: dict[str, Any]) -> str:
    """Compact JSON, truncated to 4 KB with ``truncated: true`` (ANOMALY_DETECTION.md §8)."""
    text = json.dumps(detail, separators=(",", ":"), default=str)
    if len(text.encode("utf-8")) <= DETAIL_MAX_BYTES:
        return text
    slim = {k: detail[k] for k in ("rule", "metric", "params") if k in detail}
    slim["truncated"] = True
    return json.dumps(slim, separators=(",", ":"), default=str)


def insert_event(
    con: sqlite3.Connection,
    *,
    rule: str,
    metric: str,
    severity: str,
    started_at_ms: int,
    peak_value: float,
    threshold_value: float,
    sample_count: int,
    detail: dict[str, Any],
) -> int:
    with con:
        cur = con.execute(
            """
            INSERT INTO anomaly_events (rule, metric, severity, started_at_ms, peak_value,
                                        threshold_value, sample_count, detail)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (rule, metric, severity, started_at_ms, peak_value, threshold_value, sample_count,
             encode_detail(detail)),
        )
    return int(cur.lastrowid)


def update_event_progress(
    con: sqlite3.Connection, event_id: int, *, peak_value: float, severity: str, sample_count: int
) -> None:
    """Monotonic in-place update while open: only when the peak grows or severity escalates."""
    with con:
        con.execute(
            "UPDATE anomaly_events SET peak_value = ?, severity = ?, sample_count = ? "
            "WHERE id = ? AND ended_at_ms IS NULL",
            (peak_value, severity, sample_count, event_id),
        )


def close_event(
    con: sqlite3.Connection,
    event_id: int,
    *,
    ended_at_ms: int,
    end_reason: str,
    peak_value: float,
    severity: str,
    sample_count: int,
    detail: dict[str, Any],
) -> int:
    """Single guarded UPDATE (§5.3); a double close updates zero rows."""
    with con:
        cur = con.execute(
            """
            UPDATE anomaly_events
               SET ended_at_ms = MAX(?, started_at_ms), end_reason = ?, peak_value = ?,
                   severity = ?, sample_count = ?, detail = ?
             WHERE id = ? AND ended_at_ms IS NULL
            """,
            (ended_at_ms, end_reason, peak_value, severity, sample_count, encode_detail(detail),
             event_id),
        )
    return cur.rowcount


_EVENT_COLUMNS = (
    "id, rule, metric, severity, started_at_ms, ended_at_ms, peak_value, threshold_value, "
    "sample_count, end_reason, detail"
)


def _event_from_row(row: tuple[Any, ...], *, with_detail: bool) -> dict[str, Any]:
    (event_id, rule, metric, severity, started, ended, peak, threshold, count, end_reason,
     detail) = row
    event: dict[str, Any] = {
        "id": event_id,
        "rule": rule,
        "metric": metric,
        "severity": severity,
        "started_at_ms": started,
        "started_iso": iso_from_ms(started),
        "ended_at_ms": ended,
        "ended_iso": None if ended is None else iso_from_ms(ended),
        "duration_ms": None if ended is None else ended - started,
        "peak_value": peak,
        "threshold_value": threshold,
        "sample_count": count,
        "is_open": ended is None,
        "end_reason": end_reason,
    }
    if with_detail:
        try:
            event["detail"] = json.loads(detail) if detail else None
        except ValueError:
            event["detail"] = None
    return event


def list_events(
    con: sqlite3.Connection,
    *,
    from_ms: int,
    to_ms: int,
    metric: str | None = None,
    rule: str | None = None,
    status: str = "all",
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Episodes overlapping ``[from, to]`` (§6.4), newest first."""
    rows = con.execute(
        f"""
        SELECT {_EVENT_COLUMNS} FROM anomaly_events
         WHERE started_at_ms <= :to_ms
           AND (ended_at_ms IS NULL OR ended_at_ms >= :from_ms)
           AND (:metric IS NULL OR metric = :metric)
           AND (:rule IS NULL OR rule = :rule)
           AND (:status = 'all'
                OR (:status = 'open' AND ended_at_ms IS NULL)
                OR (:status = 'closed' AND ended_at_ms IS NOT NULL))
         ORDER BY started_at_ms DESC
         LIMIT :limit
        """,
        {"from_ms": from_ms, "to_ms": to_ms, "metric": metric, "rule": rule, "status": status,
         "limit": limit},
    ).fetchall()
    return [_event_from_row(row, with_detail=False) for row in rows]


def get_event(con: sqlite3.Connection, event_id: int) -> dict[str, Any] | None:
    row = con.execute(
        f"SELECT {_EVENT_COLUMNS} FROM anomaly_events WHERE id = ?", (event_id,)
    ).fetchone()
    return None if row is None else _event_from_row(row, with_detail=True)


def count_open_events(con: sqlite3.Connection) -> int:
    return int(con.execute(
        "SELECT COUNT(*) FROM anomaly_events WHERE ended_at_ms IS NULL").fetchone()[0])


def open_event_counts(con: sqlite3.Connection) -> dict[str, int]:
    """Open episodes per severity (``resmon watch``); severities with none are omitted."""
    rows = con.execute(
        "SELECT severity, COUNT(*) FROM anomaly_events WHERE ended_at_ms IS NULL "
        "GROUP BY severity").fetchall()
    return {str(severity): int(count) for severity, count in rows}


def count_samples(con: sqlite3.Connection) -> int:
    """Stored sample rows; the ``/metrics`` scrape needs only this, not ``table_counts``."""
    return int(con.execute("SELECT COUNT(*) FROM samples").fetchone()[0])


# --------------------------------------------------------------------------------------
# Capacity forecast and report facts (v2 Phase 6)
# --------------------------------------------------------------------------------------


def latest_disk_space(
    con: sqlite3.Connection, *, from_ms: int, to_ms: int
) -> tuple[int, int, int] | None:
    """Newest ``(ts_ms, used, total)`` disk-space reading in the range, skipping gaps and NULLs."""
    row = con.execute(
        "SELECT ts_ms, disk_space_used_bytes, disk_space_total_bytes FROM samples "
        "WHERE ts_ms BETWEEN ? AND ? AND is_gap = 0 AND disk_space_used_bytes IS NOT NULL "
        "AND disk_space_total_bytes > 0 ORDER BY ts_ms DESC LIMIT 1",
        (from_ms, to_ms),
    ).fetchone()
    return None if row is None else (int(row[0]), int(row[1]), int(row[2]))


def disk_space_fit_sums(
    con: sqlite3.Connection, *, from_ms: int, to_ms: int, total_bytes: int,
    origin_ms: int, origin_bytes: int,
) -> dict[str, float | int | None]:
    """Least-squares sums for used bytes over time, in one aggregate query.

    ``x`` is days since ``origin_ms`` and ``y`` is bytes minus ``origin_bytes``: both stay small,
    so the float sums keep their precision even over a 7-day window. Only rows of the same
    volume size count, so a changed disk-space path never bends the line.
    """
    row = con.execute(
        """
        SELECT COUNT(*), MIN(ts_ms), MAX(ts_ms),
               SUM(x), SUM(y), SUM(x * x), SUM(x * y)
          FROM (SELECT ts_ms,
                       (ts_ms - :origin) / 86400000.0 AS x,
                       CAST(disk_space_used_bytes - :y0 AS REAL) AS y
                  FROM samples
                 WHERE ts_ms BETWEEN :from_ms AND :to_ms
                   AND is_gap = 0
                   AND disk_space_used_bytes IS NOT NULL
                   AND disk_space_total_bytes = :total)
        """,
        {"origin": origin_ms, "y0": origin_bytes, "from_ms": from_ms, "to_ms": to_ms,
         "total": total_bytes},
    ).fetchone()
    count, first, last, sx, sy, sxx, sxy = row
    return {"n": int(count), "first_ms": first, "last_ms": last, "sx": sx, "sy": sy,
            "sxx": sxx, "sxy": sxy}


def run_facts_before(con: sqlite3.Connection, to_ms: int) -> dict[str, Any] | None:
    """Host facts of the newest collector run that started by ``to_ms`` (report header)."""
    row = con.execute(
        "SELECT host, platform, python_version, psutil_version, app_version, sample_interval_ms "
        "FROM collector_runs WHERE started_at_ms <= ? ORDER BY started_at_ms DESC LIMIT 1",
        (to_ms,),
    ).fetchone()
    if row is None:
        return None
    keys = ("host", "platform", "python_version", "psutil_version", "app_version",
            "sample_interval_ms")
    return dict(zip(keys, row, strict=True))


# --------------------------------------------------------------------------------------
# Multi-host ingestion (v2 Phase 10)
# --------------------------------------------------------------------------------------


def _upsert_setting(con: sqlite3.Connection, key: str, value: str, now_ms: int) -> None:
    con.execute(
        "INSERT INTO app_settings (key, value, updated_at_ms) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at_ms = excluded.updated_at_ms",
        (key, value, now_ms))


def _upsert_event(con: sqlite3.Connection, event: dict[str, Any]) -> str:
    """``inserted``, ``updated`` or ``unchanged``. A closed episode is final: replays change nothing."""
    key = (event["rule"], event["metric"], event["started_at_ms"])
    row = con.execute(
        "SELECT id, ended_at_ms, severity, peak_value, sample_count FROM anomaly_events "
        "WHERE rule = ? AND metric = ? AND started_at_ms = ?", key).fetchone()
    detail = encode_detail(event["detail"])
    closing = event["ended_at_ms"] is not None
    if row is None:
        if not closing:
            # At most one open episode per (rule, metric): an older one the agent never closed here
            # (its close was pruned or lost) ends where the new one starts.
            con.execute(
                "UPDATE anomaly_events SET ended_at_ms = MAX(?, started_at_ms), "
                "end_reason = 'shutdown_unknown' WHERE rule = ? AND metric = ? "
                "AND ended_at_ms IS NULL AND started_at_ms < ?",
                (event["started_at_ms"], event["rule"], event["metric"], event["started_at_ms"]))
            newer_open = con.execute(
                "SELECT 1 FROM anomaly_events WHERE rule = ? AND metric = ? AND ended_at_ms IS NULL",
                (event["rule"], event["metric"])).fetchone()
            if newer_open:
                return "unchanged"  # a stale open from before a newer episode: nothing to record
        con.execute(
            "INSERT INTO anomaly_events (rule, metric, severity, started_at_ms, ended_at_ms, "
            "peak_value, threshold_value, sample_count, end_reason, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*key[:2], event["severity"], event["started_at_ms"], event["ended_at_ms"],
             event["peak_value"], event["threshold_value"], event["sample_count"],
             event["end_reason"], detail))
        return "inserted"
    event_id, stored_end, severity, peak, count = row
    if stored_end is not None:
        return "unchanged"
    if closing:
        con.execute(
            "UPDATE anomaly_events SET ended_at_ms = MAX(?, started_at_ms), end_reason = ?, "
            "severity = ?, peak_value = ?, sample_count = ?, detail = ? WHERE id = ?",
            (event["ended_at_ms"], event["end_reason"], event["severity"], event["peak_value"],
             event["sample_count"], detail, event_id))
        return "updated"
    if (severity, peak, count) == (event["severity"], event["peak_value"], event["sample_count"]):
        return "unchanged"
    con.execute("UPDATE anomaly_events SET severity = ?, peak_value = ?, sample_count = ?, "
                "detail = ? WHERE id = ?",
                (event["severity"], event["peak_value"], event["sample_count"], detail, event_id))
    return "updated"


def _upsert_run(con: sqlite3.Connection, run: dict[str, Any]) -> None:
    row = con.execute("SELECT id, ended_at_ms FROM collector_runs WHERE started_at_ms = ?",
                      (run["started_at_ms"],)).fetchone()
    if row is None:
        con.execute(
            "INSERT INTO collector_runs (started_at_ms, ended_at_ms, host, platform, python_version, "
            "psutil_version, app_version, sample_interval_ms, exit_reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run["started_at_ms"], run["ended_at_ms"], run["host"], run["platform"],
             run["python_version"], run["psutil_version"], run["app_version"],
             run["sample_interval_ms"], run["exit_reason"]))
    elif row[1] is None and run["ended_at_ms"] is not None:
        con.execute("UPDATE collector_runs SET ended_at_ms = ?, exit_reason = ? WHERE id = ?",
                    (run["ended_at_ms"], run["exit_reason"], row[0]))


def ingest_batch(
    con: sqlite3.Connection,
    *,
    samples: list[Reading],
    events: list[dict[str, Any]],
    runs: list[dict[str, Any]],
    settings: dict[str, str],
    now_ms: int,
) -> dict[str, Any]:
    """Write one validated agent batch in a single transaction; replays are harmless.

    Samples are keyed by ``ts_ms`` (the host database belongs to one host, so this is
    ``(host_id, ts_ms)``); duplicates are counted, not re-written. Events are upserted by
    ``(rule, metric, started_at_ms)`` and runs by ``started_at_ms``.
    """
    counts = {"accepted": 0, "duplicates": 0, "events_inserted": 0, "events_updated": 0,
              "events_unchanged": 0}
    with con:
        existing: set[int] = set()
        stamps = [reading.ts_ms for reading in samples]
        for start in range(0, len(stamps), 500):
            chunk = stamps[start:start + 500]
            marks = ",".join("?" * len(chunk))
            existing.update(row[0] for row in con.execute(
                f"SELECT ts_ms FROM samples WHERE ts_ms IN ({marks})", chunk))
        for reading in samples:
            if reading.ts_ms in existing:
                counts["duplicates"] += 1
                continue
            con.execute(_SAMPLE_INSERT_SQL, _sample_params(reading))
            counts["accepted"] += 1
        for run in runs:
            _upsert_run(con, run)
        for event in sorted(events, key=lambda item: item["started_at_ms"]):
            counts[f"events_{_upsert_event(con, event)}"] += 1
        for key, value in settings.items():
            _upsert_setting(con, key, value, now_ms)
    counts["last_ts_ms"] = last_sample_ts(con)
    return counts


# --------------------------------------------------------------------------------------
# Summary statistics (§6.4)
# --------------------------------------------------------------------------------------

_SUMMARY_EXPR: dict[str, tuple[str, str]] = {
    "cpu": ("cpu_percent", "percent"),
    "memory": (
        (
            "CASE WHEN mem_total_bytes > 0 AND mem_available_bytes IS NOT NULL THEN "
            "(mem_total_bytes - mem_available_bytes) * 100.0 / mem_total_bytes END"
        ),
        "percent",
    ),
    "disk_read": ("disk_read_bps", "bytes_per_second"),
    "disk_write": ("disk_write_bps", "bytes_per_second"),
    "net_sent": ("net_sent_bps", "bytes_per_second"),
    "net_recv": ("net_recv_bps", "bytes_per_second"),
}


def summary(con: sqlite3.Connection, *, from_ms: int, to_ms: int) -> dict[str, Any]:
    """Min/avg/max/p95 (nearest rank) per metric over a window."""
    total, gaps = con.execute(
        "SELECT COUNT(*), COALESCE(SUM(is_gap), 0) FROM samples WHERE ts_ms BETWEEN ? AND ?",
        (from_ms, to_ms),
    ).fetchone()
    metrics: dict[str, Any] = {}
    for metric, (expr, unit) in _SUMMARY_EXPR.items():
        values = [
            row[0]
            for row in con.execute(
                f"SELECT v FROM (SELECT {expr} AS v FROM samples WHERE ts_ms BETWEEN ? AND ?) "
                "WHERE v IS NOT NULL ORDER BY v ASC",
                (from_ms, to_ms),
            )
        ]
        if not values:
            metrics[metric] = {"min": None, "avg": None, "max": None, "p95": None,
                               "unit": unit, "samples": 0}
            continue
        rank = max(1, math.ceil(0.95 * len(values)))
        stats = {
            "min": values[0],
            "avg": sum(values) / len(values),
            "max": values[-1],
            "p95": values[rank - 1],
        }
        if unit == "percent":
            stats = {k: round(v, 1) for k, v in stats.items()}
        metrics[metric] = {**stats, "unit": unit, "samples": len(values)}
    open_events = con.execute(
        "SELECT COUNT(*) FROM anomaly_events WHERE ended_at_ms IS NULL AND started_at_ms <= ?",
        (to_ms,),
    ).fetchone()[0]
    return {
        "from_ms": from_ms,
        "to_ms": to_ms,
        "sample_count": total,
        "gap_count": gaps,
        "open_events": open_events,
        "metrics": metrics,
    }


# --------------------------------------------------------------------------------------
# Retention (§7) and diagnostics
# --------------------------------------------------------------------------------------


def prune(
    con: sqlite3.Connection,
    *,
    samples_days: int,
    events_days: int,
    runs_days: int,
    now_ms: int,
    dry_run: bool = False,
) -> dict[str, int]:
    """Apply retention. ``0`` days disables pruning for that table. Open episodes survive."""
    result = {"samples": 0, "events": 0, "runs": 0}
    if samples_days > 0:
        cutoff = now_ms - samples_days * DAY_MS
        if dry_run:
            result["samples"] = con.execute(
                "SELECT COUNT(*) FROM samples WHERE ts_ms < ?", (cutoff,)).fetchone()[0]
        else:
            while True:  # chunked so the collector can write between chunks
                with con:
                    deleted = con.execute(
                        "DELETE FROM samples WHERE ts_ms IN (SELECT ts_ms FROM samples "
                        "WHERE ts_ms < ? ORDER BY ts_ms LIMIT ?)",
                        (cutoff, PRUNE_CHUNK),
                    ).rowcount
                result["samples"] += deleted
                if deleted < PRUNE_CHUNK:
                    break
    for key, table, days in (("events", "anomaly_events", events_days),
                             ("runs", "collector_runs", runs_days)):
        if days <= 0:
            continue
        cutoff = now_ms - days * DAY_MS
        where = f"FROM {table} WHERE ended_at_ms IS NOT NULL AND started_at_ms < ?"
        if dry_run:
            result[key] = con.execute(f"SELECT COUNT(*) {where}", (cutoff,)).fetchone()[0]
        else:
            with con:
                result[key] = con.execute(f"DELETE {where}", (cutoff,)).rowcount
    return result


def table_counts(con: sqlite3.Connection) -> dict[str, Any]:
    samples, oldest, newest, gaps = con.execute(
        "SELECT COUNT(*), MIN(ts_ms), MAX(ts_ms), COALESCE(SUM(is_gap), 0) FROM samples"
    ).fetchone()
    events, open_events = con.execute(
        "SELECT COUNT(*), COALESCE(SUM(ended_at_ms IS NULL), 0) FROM anomaly_events"
    ).fetchone()
    runs = con.execute("SELECT COUNT(*) FROM collector_runs").fetchone()[0]
    return {
        "samples": samples,
        "oldest_ts_ms": oldest,
        "newest_ts_ms": newest,
        "gap_rows": gaps,
        "events": events,
        "open_events": open_events,
        "runs": runs,
    }


# --------------------------------------------------------------------------------------
# Alert delivery and mute state (v2 Phase 2)
# --------------------------------------------------------------------------------------

ALERT_CHANNELS: tuple[str, ...] = ("webhook", "email")
ALERT_TRIGGERS: tuple[str, ...] = ("open", "escalated", "closed", "test")
ALERT_STATUSES: tuple[str, ...] = ("pending", "sent", "failed", "suppressed")
ALERT_SUPPRESS_REASONS: tuple[str, ...] = ("muted", "cooldown")


def insert_alert_delivery(
    con: sqlite3.Connection,
    *,
    event_id: int | None,
    trigger: str,
    channel: str,
    status: str,
    created_at_ms: int,
    attempts: int = 0,
    last_error: str | None = None,
    reason: str | None = None,
    sent_at_ms: int | None = None,
    next_retry_at_ms: int | None = None,
) -> int | None:
    """Insert one delivery row. Returns ``None`` when the unique key already exists."""
    with con:
        cur = con.execute(
            """
            INSERT OR IGNORE INTO alert_deliveries (
                event_id, trigger, channel, status, attempts, last_error, reason,
                created_at_ms, sent_at_ms, next_retry_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (event_id, trigger, channel, status, attempts, last_error, reason,
             created_at_ms, sent_at_ms, next_retry_at_ms),
        )
    if cur.rowcount == 0:
        return None
    return int(cur.lastrowid)


def recent_delivery_in_cooldown(
    con: sqlite3.Connection, *, channel: str, rule: str, metric: str, since_ms: int
) -> bool:
    """True when a non-suppressed delivery exists for this rule/metric/channel since ``since_ms``."""
    row = con.execute(
        """
        SELECT 1
          FROM alert_deliveries d
          JOIN anomaly_events e ON e.id = d.event_id
         WHERE d.channel = ?
           AND d.status != 'suppressed'
           AND d.created_at_ms > ?
           AND e.rule = ?
           AND e.metric = ?
         LIMIT 1
        """,
        (channel, since_ms, rule, metric),
    ).fetchone()
    return row is not None


def due_alert_deliveries(
    con: sqlite3.Connection, *, now_ms: int, limit: int = 20
) -> list[dict[str, Any]]:
    """Pending delivery rows whose retry time has arrived, oldest first."""
    rows = con.execute(
        f"""
        SELECT {_DELIVERY_COLUMNS}
          FROM alert_deliveries d
          LEFT JOIN anomaly_events e ON e.id = d.event_id
         WHERE d.status = 'pending'
           AND (d.next_retry_at_ms IS NULL OR d.next_retry_at_ms <= ?)
         ORDER BY d.id ASC
         LIMIT ?
        """,
        (now_ms, limit),
    ).fetchall()
    return [_delivery_from_row(row) for row in rows]


def update_alert_delivery(
    con: sqlite3.Connection,
    delivery_id: int,
    *,
    status: str,
    attempts: int,
    last_error: str | None,
    sent_at_ms: int | None,
    next_retry_at_ms: int | None,
    reason: str | None = None,
) -> None:
    with con:
        con.execute(
            """
            UPDATE alert_deliveries
               SET status = ?, attempts = ?, last_error = ?, sent_at_ms = ?,
                   next_retry_at_ms = ?, reason = ?
             WHERE id = ?
            """,
            (status, attempts, last_error, sent_at_ms, next_retry_at_ms, reason, delivery_id),
        )


_DELIVERY_COLUMNS = (
    "d.id, d.event_id, d.trigger, d.channel, d.status, d.attempts, d.last_error, "
    "d.reason, d.created_at_ms, d.sent_at_ms, d.next_retry_at_ms, e.rule, e.metric"
)


def _delivery_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    (delivery_id, event_id, trigger, channel, status, attempts, last_error, reason,
     created_at_ms, sent_at_ms, next_retry_at_ms, rule, metric) = row
    return {
        "id": delivery_id,
        "event_id": event_id,
        "trigger": trigger,
        "channel": channel,
        "status": status,
        "attempts": attempts,
        "last_error": last_error,
        "reason": reason,
        "created_at_ms": created_at_ms,
        "created_iso": iso_from_ms(created_at_ms),
        "sent_at_ms": sent_at_ms,
        "sent_iso": None if sent_at_ms is None else iso_from_ms(sent_at_ms),
        "next_retry_at_ms": next_retry_at_ms,
        "next_retry_iso": None if next_retry_at_ms is None else iso_from_ms(next_retry_at_ms),
        "rule": rule,
        "metric": metric,
    }


def get_alert_delivery(con: sqlite3.Connection, delivery_id: int) -> dict[str, Any] | None:
    row = con.execute(
        f"""
        SELECT {_DELIVERY_COLUMNS}
          FROM alert_deliveries d
          LEFT JOIN anomaly_events e ON e.id = d.event_id
         WHERE d.id = ?
        """,
        (delivery_id,),
    ).fetchone()
    return None if row is None else _delivery_from_row(row)


def list_alert_deliveries(
    con: sqlite3.Connection, *, event_id: int | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    """Delivery history, newest first. The caller enforces the 200-row cap."""
    rows = con.execute(
        f"""
        SELECT {_DELIVERY_COLUMNS}
          FROM alert_deliveries d
          LEFT JOIN anomaly_events e ON e.id = d.event_id
         WHERE (:event_id IS NULL OR d.event_id = :event_id)
         ORDER BY d.created_at_ms DESC, d.id DESC
         LIMIT :limit
        """,
        {"event_id": event_id, "limit": limit},
    ).fetchall()
    return [_delivery_from_row(row) for row in rows]


def alert_delivery_counts(con: sqlite3.Connection) -> dict[str, int]:
    counts = {status: 0 for status in ALERT_STATUSES}
    for status, count in con.execute(
        "SELECT status, COUNT(*) FROM alert_deliveries GROUP BY status"
    ).fetchall():
        counts[str(status)] = int(count)
    counts["total"] = sum(counts[status] for status in ALERT_STATUSES)
    return counts


def get_alert_state(con: sqlite3.Connection) -> dict[str, Any]:
    row = con.execute(
        "SELECT muted_until_ms, updated_at_ms FROM alert_state WHERE id = 1"
    ).fetchone()
    if row is None:
        return {"muted_until_ms": None, "updated_at_ms": None}
    return {"muted_until_ms": row[0], "updated_at_ms": row[1]}


def set_alert_mute(con: sqlite3.Connection, *, muted_until_ms: int | None, updated_at_ms: int) -> None:
    with con:
        con.execute(
            """
            INSERT INTO alert_state (id, muted_until_ms, updated_at_ms)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                muted_until_ms = excluded.muted_until_ms,
                updated_at_ms = excluded.updated_at_ms
            """,
            (muted_until_ms, updated_at_ms),
        )


# --------------------------------------------------------------------------------------
# Application settings (v2 Phase 3: saved threshold override)
# --------------------------------------------------------------------------------------

THRESHOLDS_KEY = "thresholds"


def get_app_setting(con: sqlite3.Connection, key: str) -> str | None:
    row = con.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def get_app_setting_json(con: sqlite3.Connection, key: str) -> Any:
    """Parsed JSON value of ``key``, or ``None`` when absent or unreadable."""
    text = get_app_setting(con, key)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        log.warning("ignoring app_settings row %s: value is not valid JSON", key)
        return None


def set_app_setting(con: sqlite3.Connection, key: str, value: str, updated_at_ms: int) -> None:
    with con:
        con.execute(
            """
            INSERT INTO app_settings (key, value, updated_at_ms)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at_ms = excluded.updated_at_ms
            """,
            (key, value, updated_at_ms),
        )


def delete_app_setting(con: sqlite3.Connection, key: str) -> int:
    with con:
        return int(con.execute("DELETE FROM app_settings WHERE key = ?", (key,)).rowcount)


def apply_thresholds_update(
    con: sqlite3.Connection,
    *,
    values_json: str | None,
    updated_at_ms: int,
    close_static: bool,
    now_ms: int,
) -> int:
    """One transaction: store/remove the thresholds override and close open static episodes.

    ``values_json=None`` deletes the override row (reset). When ``close_static`` is true,
    every open ``static_threshold`` episode closes with ``end_reason = 'manual'`` at the newest
    stored sample time (or ``now_ms`` when the database has no samples). Z-score opens stay
    open. Returns the number of closed event rows.
    """
    with con:
        if values_json is None:
            con.execute("DELETE FROM app_settings WHERE key = ?", (THRESHOLDS_KEY,))
        else:
            con.execute(
                """
                INSERT INTO app_settings (key, value, updated_at_ms)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at_ms = excluded.updated_at_ms
                """,
                (THRESHOLDS_KEY, values_json, updated_at_ms),
            )
        if not close_static:
            return 0
        cur = con.execute(
            """
            UPDATE anomaly_events
               SET ended_at_ms = MAX(
                       started_at_ms,
                       COALESCE((SELECT MAX(ts_ms) FROM samples), ?)
                   ),
                   end_reason = 'manual'
             WHERE rule = 'static_threshold' AND ended_at_ms IS NULL
            """,
            (now_ms,),
        )
        return int(cur.rowcount)
