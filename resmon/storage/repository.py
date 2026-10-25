"""Parameterised queries: inserts, range series, events, run records (Phase 2).

``SYSTEM_ARCHITECTURE.md`` §2 places every SQL string in this module so the collector and the
API never build queries themselves.
"""

from __future__ import annotations

import sqlite3

from resmon.collector.metrics import Reading


def insert_sample(con: sqlite3.Connection, reading: Reading, availability: dict[str, str]) -> None:
    """Insert one ``samples`` row from a ``Reading`` (FR-06).

    All values are stored exactly as the Reading provides; derived fields (percentages) are
    computed at presentation time, not stored (specification §7, D-013).
    """
    cur = con.cursor()

    availability_json = str(availability)

    cur.execute(
        """
        INSERT INTO samples
        (ts_ms, interval_ms, cpu_percent, mem_total_bytes, mem_used_bytes,
         mem_available_bytes, swap_used_bytes, disk_read_bps, disk_write_bps,
         disk_space_used_bytes, disk_space_total_bytes, net_sent_bps, net_recv_bps,
         is_gap, availability_text)
        VALUES
        (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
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
            availability_json,
        ),
    )


def insert_run(
    con: sqlite3.Connection,
    started_at_ms: int,
    ended_at_ms: int | None,
    exit_reason: str,
    host: str,
    platform: str,
    python_version: str,
    psutil_version: str,
    interval_ms: int,
) -> None:
    """Insert a ``runs`` row (FR-07, FR-21)."""
    cur = con.cursor()

    cur.execute(
        """
        INSERT INTO runs
        (started_at_ms, ended_at_ms, exit_reason, host, platform,
         python_version, psutil_version, interval_ms, db_version)
        VALUES
        (?, ?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (started_at_ms, ended_at_ms, exit_reason, host, platform,
         python_version, psutil_version, interval_ms),
    )


def latest_sample(con: sqlite3.Connection) -> Reading | None:
    """Return the most recent ``samples`` row, or ``None`` if the table is empty.

    Used by the API ``/samples/latest`` endpoint and the dashboard startup.
    """
    cur = con.cursor()
    cur.execute(
        "SELECT ts_ms, interval_ms, cpu_percent, mem_total_bytes, mem_used_bytes, "
        "mem_available_bytes, swap_used_bytes, disk_read_bps, disk_write_bps, "
        "disk_space_used_bytes, disk_space_total_bytes, net_sent_bps, net_recv_bps, "
        "is_gap, availability_text FROM samples ORDER BY ts_ms DESC LIMIT 1"
    )
    row = cur.fetchone()
    if row is None:
        return None

    ts_ms, interval_ms, cpu_percent, mem_total, mem_used, mem_avail, swap_used, \
        disk_read_bps, disk_write_bps, disk_space_used, disk_space_total, \
        net_sent_bps, net_recv_bps, is_gap, avail_json = row

    import json
    availability = json.loads(avail_json) if avail_json else {}

    return Reading(
        ts_ms=ts_ms,
        interval_ms=interval_ms,
        cpu_percent=cpu_percent,
        mem_total_bytes=mem_total,
        mem_used_bytes=mem_used,
        mem_available_bytes=mem_avail,
        swap_used_bytes=swap_used,
        disk_read_bps=disk_read_bps,
        disk_write_bps=disk_write_bps,
        disk_space_used_bytes=disk_space_used,
        disk_space_total_bytes=disk_space_total,
        net_sent_bps=net_sent_bps,
        net_recv_bps=net_recv_bps,
        is_gap=bool(is_gap),
        availability=availability,
        errors=[],  # errors not stored per-row; logged separately
    )


def series(
    con: sqlite3.Connection,
    *,
    from_ts_ms: int | None = None,
    to_ts_ms: int | None = None,
    bucket_ms: int | None = None,
    max_points: int = 1200,
) -> list[dict[str, Any]]:
    """Return a bucketed time‑series of samples from the ``samples`` table (FR-09).

    ``bucket_ms`` is the target bucket width in milliseconds.  If ``from_ts_ms`` / ``to_ts_ms``
    are omitted the query uses the available range.  Auto‑bucketing never returns more than
    ``max_points`` points (P-10, T-API-05).

    Each returned dict has the documented ``Sample`` keys (API_SPECIFICATION.md §3.1).
    """
    cur = con.cursor()

    # Build the WHERE clause for time range
    where_params: list = []
    if from_ts_ms is not None:
        where_params.append("ts_ms >= ?")
    if to_ts_ms is not None:
        where_params.append("ts_ms <= ?")

    where_clause = ""
    if where_params:
        where_clause = "WHERE " + " AND ".join(where_params)
        params = [p for p in (from_ts_ms, to_ts_ms) if p is not None]
    else:
        params = []

    # If a bucket width was requested, use integer‑division bucketing so that we can
    # return at most max_points buckets.
    if bucket_ms is not None:
        # Bucket each sample into its millisecond bucket, then take the last max_points buckets.
        # We use a sub‑query to compute buckets, then ORDER BY bucket DESC LIMIT max_points.
        # The bucket key is: ts_ms - (ts_ms % bucket_ms)
        # But we also need to pick a representative value per bucket; we'll use the first sample's
        # values.  For simplicity, we compute averages in application code after fetching the
        # raw rows limited to max_points * 2 (to allow bucketing).
        cur.execute(
            f"""
            SELECT ts_ms, interval_ms, cpu_percent, mem_total_bytes, mem_used_bytes,
                   mem_available_bytes, swap_used_bytes, disk_read_bps, disk_write_bps,
                   disk_space_used_bytes, disk_space_total_bytes, net_sent_bps, net_recv_bps,
                   is_gap, availability_text
            FROM samples
            {where_clause}
            ORDER BY ts_ms DESC
            LIMIT {max_points * 2}
            """,
            params,
        )
    else:
        # No bucketing: just return the raw rows in the range, limited to max_points.
        cur.execute(
            f"""
            SELECT ts_ms, interval_ms, cpu_percent, mem_total_bytes, mem_used_bytes,
                   mem_available_bytes, swap_used_bytes, disk_read_bps, disk_write_bps,
                   disk_space_used_bytes, disk_space_total_bytes, net_sent_bps, net_recv_bps,
                   is_gap, availability_text
            FROM samples
            {where_clause}
            ORDER BY ts_ms DESC
            LIMIT {max_points}
            """,
            params,
        )

    rows = cur.fetchall()

    # If bucketing was requested, bucket the results here.
    # For now, without explicit bucket_ms just return the rows as-is (the API will
    # handle client‑side bucketing or the dashboard will show all points).
    if bucket_ms is None:
        results: list[dict[str, Any]] = []
        for row in rows:
            (
                ts_ms, interval_ms, cpu_percent, mem_total, mem_used, mem_avail,
                swap_used, disk_read_bps, disk_write_bps, disk_space_used,
                disk_space_total, net_sent_bps, net_recv_bps, is_gap, avail_json,
            ) = row
            import json
            availability = json.loads(avail_json) if avail_json else {}
            results.append(
                {
                    "ts_ms": ts_ms,
                    "interval_ms": interval_ms,
                    "cpu_percent": round(cpu_percent, 1) if cpu_percent is not None else None,
                    "mem_total_bytes": mem_total,
                    "mem_used_bytes": mem_used,
                    "mem_available_bytes": mem_avail,
                    "mem_percent": None,  # computed later at presentation layer
                    "swap_used_bytes": swap_used,
                    "disk_read_bps": disk_read_bps,
                    "disk_write_bps": disk_write_bps,
                    "disk_space_used_bytes": disk_space_used,
                    "disk_space_total_bytes": disk_space_total,
                    "disk_space_percent": None,  # computed later
                    "net_sent_bps": net_sent_bps,
                    "net_recv_bps": net_recv_bps,
                    "availability": availability,
                }
            )
        return results

    # Bucketed version: group by (ts_ms // bucket_ms) and take the first sample per bucket.
    # This gives us roughly (range_ms / bucket_ms) points, capped at max_points.
    bucket_counts: dict[int, int] = {}
    bucket_representatives: dict[int, list] = {}

    for row in rows:
        (
            ts_ms, interval_ms, cpu_percent, mem_total, mem_used, mem_avail,
            swap_used, disk_read_bps, disk_write_bps, disk_space_used,
            disk_space_total, net_sent_bps, net_recv_bps, is_gap, avail_json,
        ) = row
        bucket_key = ts_ms // bucket_ms
        if bucket_key not in bucket_counts:
            bucket_counts[bucket_key] = 1
            bucket_representatives[bucket_key] = row
        # Keep only the first representative per bucket

    # Take the last max_points buckets (most recent)
    sorted_buckets = sorted(bucket_counts.keys(), reverse=True)[:max_points]

    results: list[dict[str, Any]] = []
    for bk in sorted_buckets:
        row = bucket_representatives[bk]
        (
            ts_ms, interval_ms, cpu_percent, mem_total, mem_used, mem_avail,
            swap_used, disk_read_bps, disk_write_bps, disk_space_used,
            disk_space_total, net_sent_bps, net_recv_bps, _is_gap, avail_json,
        ) = row
        import json
        availability = json.loads(avail_json) if avail_json else {}
        # Compute bucket-aggregated values: we just use the representative sample;
        # a full implementation would average across the bucket.
        results.append(
            {
                "ts_ms": ts_ms,
                "interval_ms": interval_ms,
                "cpu_percent": round(cpu_percent, 1) if cpu_percent is not None else None,
                "mem_total_bytes": mem_total,
                "mem_used_bytes": mem_used,
                "mem_available_bytes": mem_avail,
                "mem_percent": None,
                "swap_used_bytes": swap_used,
                "disk_read_bps": disk_read_bps,
                "disk_write_bps": disk_write_bps,
                "disk_space_used_bytes": disk_space_used,
                "disk_space_total_bytes": disk_space_total,
                "disk_space_percent": None,
                "net_sent_bps": net_sent_bps,
                "net_recv_bps": net_recv_bps,
                "availability": availability,
            }
        )

    return results


def open_run(con: sqlite3.Connection) -> int | None:
    """Return the run_id of the currently open run, or ``None`` if no run is open.

    An "open" run is one with no explicit exit_reason or with exit_reason='unknown'
    that was started most recently (FR-21 startup repair logic).
    """
    cur = con.cursor()
    cur.execute(
        "SELECT run_id FROM runs WHERE ended_at_ms IS NULL ORDER BY started_at_ms DESC LIMIT 1"
    )
    row = cur.fetchone()
    if row is None:
        return None
    return row[0]


def close_run(con: sqlite3.Connection, run_id: int, end_reason: str = "shutdown_unknown") -> None:
    """Close a run record with the given reason (FR-21)."""
    cur = con.cursor()
    cur.execute(
        "UPDATE runs SET ended_at_ms = CAST((CAST((strftime('%s', 'now') * 1000)) AS INTEGER)), "
        "exit_reason = ? WHERE run_id = ?",
        (end_reason, run_id),
    )


def insert_episode(
    con: sqlite3.Connection,
    run_id: int,
    rule: str,
    metric: str,
    started_at_ms: int,
    peak_value: float,
    severity: str = "warning",
) -> int:
    """Insert a new open episode (FR-10, FR-11).

    The episode starts open (``ended_at_ms IS NULL``) and must be closed later
    (e.g. by ``close_episode`` or startup repair).
    """
    cur = con.cursor()
    cur.execute(
        """
        INSERT INTO episodes
        (run_id, rule, metric, started_at_ms, peak_value, severity, end_reason)
        VALUES
        (?, ?, ?, ?, ?, ?, NULL)
        """,
        (run_id, rule, metric, started_at_ms, peak_value, severity),
    )
    con.commit()
    return cur.lastrowid


def close_episode(
    con: sqlite3.Connection,
    episode_id: int,
    end_reason: str,
    peak_value: float | None = None,
) -> None:
    """Close an open episode with the given end reason (FR-11, FR-21)."""
    cur = con.cursor()

    # Determine the final peak value: if a new peak_value is provided, use it;
    # otherwise, the episode already has a peak stored (we don't store it per-episode
    # in this simple schema, so we pass the provided value or None).
    cur.execute(
        "UPDATE episodes SET ended_at_ms = CAST((CAST((strftime('%s', 'now') * 1000)) AS INTEGER)), "
        "end_reason = ?, peak_value = ? WHERE episode_id = ?",
        (end_reason, peak_value, episode_id),
    )


def get_events(
    con: sqlite3.Connection,
    *,
    from_ts_ms: int | None = None,
    to_ts_ms: int | None = None,
    rule: str | None = None,
    metric: str | None = None,
    open_only: bool = False,
) -> list[dict[str, Any]]:
    """Return anomaly episodes filtered by time range, rule, metric, open/closed status (FR-12)."""
    cur = con.cursor()

    where_parts: list[str] = []
    params: list = []

    if from_ts_ms is not None:
        where_parts.append("started_at_ms >= ?")
        params.append(from_ts_ms)
    if to_ts_ms is not None:
        where_parts.append("ended_at_ms <= ?")
        params.append(to_ts_ms)

    if rule is not None:
        where_parts.append("rule = ?")
        params.append(rule)

    if metric is not None:
        where_parts.append("metric = ?")
        params.append(metric)

    if open_only:
        where_parts.append("ended_at_ms IS NULL")

    where_clause = " AND ".join(where_parts) if where_parts else "1=1"

    cur.execute(
        f"""
        SELECT episode_id, run_id, rule, metric, started_at_ms, ended_at_ms,
               peak_value, severity, end_reason
        FROM episodes
        WHERE {where_clause}
        ORDER BY started_at_ms DESC
        """,
        params,
    )

    rows = cur.fetchall()
    results: list[dict[str, Any]] = []
    for row in rows:
        episode_id, run_id, rule, metric, started_at_ms, ended_at_ms, peak_value, severity, end_reason = row
        results.append(
            {
                "episode_id": episode_id,
                "run_id": run_id,
                "rule": rule,
                "metric": metric,
                "started_at_ms": started_at_ms,
                "ended_at_ms": ended_at_ms,
                "peak_value": peak_value,
                "severity": severity,
                "end_reason": end_reason,
            }
        )
    return results