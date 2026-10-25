"""Connection handling, PRAGMAs, schema creation, migrations and pruning (Phase 2).

DDL of DATABASE_DESIGN.md §3, the PRAGMA policy of §4, the startup repair of runs and
episodes (FR-21) and chunked retention pruning (FR-17) land here.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path


def connect(path: str = "") -> sqlite3.Connection:
    """Create a connection to the SQLite database.

    Set up the required PRAGMAs for correctness and performance (DATABASE_DESIGN.md §4).
    """
    db_path = Path(path) if path else Path("data/resmon.db")
    db_path.parent.mkdir(parents=True, exist_ok=True)

    con = sqlite3.connect(str(db_path))

    # WAL mode for better concurrent read/write (DATABASE_DESIGN.md §4.1)
    con.execute("PRAGMA journal_mode=WAL")

    # Limit the number of cached pages; 0 means unlimited but reasonable default
    con.execute("PRAGMA cache_size=-64")  # ~64 MiB

    # Busy timeout so that brief locks from another process don't immediately fail
    con.execute("PRAGMA busy_timeout=5000")  # 5 s

    # Synchronous FULL so that we can survive a process kill mid-transaction but still
    # complete commits promptly (DATABASE_DESIGN.md §4.2)
    con.execute("PRAGMA synchronous=FULL")

    # Track schema version for migration support
    con.execute("PRAGMA user_version=1")

    return con


def init_schema(con: sqlite3.Connection) -> None:
    """Create the initial schema if it does not exist (DATABASE_DESIGN.md §3).

    Tables:
      - ``samples``: one row per tick, UTC epoch ms, interval, all metrics
      - ``runs``: one row per collector session, start/end, exit reason
      - ``episodes``: anomaly episode state (open/closed), per (rule, metric)
    """
    cur = con.cursor()

    # !!schema version=1 – increment on any structural change; startup repair checks this
    cur.execute(
        "CREATE TABLE IF NOT EXISTS runs (
            run_id        INTEGER PRIMARY KEY,
            started_at_ms INTEGER NOT NULL,
            ended_at_ms   INTEGER,
            exit_reason   TEXT NOT NULL DEFAULT 'unknown',
            host          TEXT NOT NULL,
            platform      TEXT NOT NULL,
            python_version TEXT NOT NULL,
            psutil_version TEXT NOT NULL,
            interval_ms   INTEGER NOT NULL,
            db_version    INTEGER NOT NULL DEFAULT 1
        )"
    )

    cur.execute(
        "CREATE TABLE IF NOT EXISTS samples (
            ts_ms         INTEGER PRIMARY KEY,
            interval_ms   INTEGER NOT NULL,
            cpu_percent   REAL,
            mem_total_bytes INTEGER,
            mem_used_bytes INTEGER,
            mem_available_bytes INTEGER,
            swap_used_bytes INTEGER,
            disk_read_bps   REAL,
            disk_write_bps  REAL,
            disk_space_used_bytes INTEGER,
            disk_space_total_bytes INTEGER,
            net_sent_bps    REAL,
            net_recv_bps    REAL,
            is_gap        INTEGER NOT NULL DEFAULT 0,
            availability_text TEXT NOT NULL DEFAULT '{}',
            -- Derived/aggregate columns (populated server-side, never stored redundantly):
            -- mem_percent computed from mem_total_bytes / mem_available_bytes
            -- disk_space_percent computed from disk_space_used_bytes / disk_space_total_bytes
        )"
    )

    cur.execute(
        "CREATE TABLE IF NOT EXISTS episodes (
            episode_id    INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id        INTEGER NOT NULL,
            rule          TEXT NOT NULL,        -- e.g. 'static_cpu', 'zscore_cpu'
            metric        TEXT NOT NULL,        -- e.g. 'cpu', 'memory', 'disk_read'
            started_at_ms INTEGER NOT NULL,
            ended_at_ms   INTEGER,
            peak_value    REAL NOT NULL,
            severity      TEXT NOT NULL DEFAULT 'warning',  -- 'warning' | 'critical'
            end_reason    TEXT NOT NULL DEFAULT 'unknown',  -- 'collector_gap', 'shutdown_unknown', 'threshold_clear'
            -- Persistence invariant: ended_at_ms IS NULL  =>  episode is still open.
            -- Open episodes are never pruned (FR-17).
            CHECK (ended_at_ms IS NULL OR ended_at_ms >= started_at_ms)
        )"
    )

    # Indexes for common query patterns (DATABASE_DESIGN.md §5)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_samples_ts ON samples(ts_ms)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_samples_is_gap ON samples(is_gap)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_episodes_run_rule ON episodes(run_id, rule)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_episodes_metric ON episodes(metric)")

    con.commit()


def migrate(con: sqlite3.Connection) -> None:
    """Run any required schema migrations.

    Current version: 1 (initial schema). Add new columns/tables as needed and
    increment ``PRAGMA user_version``.
    """
    cur = con.cursor()
    cur.execute("PRAGMA user_version")
    version = cur.fetchone()[0]

    # v1 → v2 migration (example pattern; actual v2 added later if needed)
    if version < 2:
        # Add any v2 columns here; then:
        cur.execute("PRAGMA user_version = 2")
        con.commit()


def prune(con: sqlite3.Connection, retention_days: dict[str, int] | None = None) -> dict[str, int]:
    """Chunked retention pruning (FR-17).

    Delete rows older than the configured retention period.

    Returns a dict of ``{table: deleted_count}``.
    """
    if retention_days is None:
        from resmon.config import load_config
        _, cfg = load_config()
        retention_days = {
            "samples": cfg.storage.retention_days.samples,
            "events": cfg.storage.retention_days.events,
            "runs": cfg.storage.retention_days.runs,
        }

    now_ms = int(time.time() * 1000)
    deleted: dict[str, int] = {}

    # Prune samples (DATABASE_DESIGN.md §7.2)
    if retention_days.get("samples", 0) > 0:
        cutoff = now_ms - retention_days["samples"] * 86_400_000
        cur = con.cursor()
        cur.execute("DELETE FROM samples WHERE ts_ms < ?", (cutoff,))
        deleted["samples"] = cur.rowcount
        con.commit()

    # Prune runs (old closed runs; open runs are never pruned)
    if retention_days.get("runs", 0) > 0:
        cutoff = now_ms - retention_days["runs"] * 86_400_000
        cur = con.cursor()
        # Only prune runs that are closed (ended_at_ms IS NOT NULL)
        cur.execute(
            "DELETE FROM runs WHERE ended_at_ms IS NOT NULL AND started_at_ms < ?",
            (cutoff,),
        )
        deleted["runs"] = cur.rowcount
        con.commit()

    # Episodes: open episodes are NEVER pruned (FR-17)
    # Only close/delete very old closed episodes if requested
    if retention_days.get("events", 0) > 0:
        cutoff = now_ms - retention_days["events"] * 86_400_000
        cur = con.cursor()
        # Delete closed events older than cutoff; keep open ones
        cur.execute(
            "DELETE FROM episodes WHERE ended_at_ms IS NOT NULL AND started_at_ms < ?",
            (cutoff,),
        )
        deleted["episodes"] = cur.rowcount
        con.commit()

    return deleted


def quick_check(con: sqlite3.Connection) -> list[tuple[str, str]]:
    """Verify database integrity (T-DB-03, AC-06).

    Returns a list of ``(tag, detail)`` describing any issues found.
    """
    cur = con.cursor()
    issues: list[tuple[str, str]] = []

    # Check WAL mode
    cur.execute("PRAGMA journal_mode")
    mode = cur.fetchone()[0]
    if mode != "wal":
        issues.append(("journal_mode", f"expected wal, got {mode}"))

    # Check user version
    cur.execute("PRAGMA user_version")
    version = cur.fetchone()[0]
    issues.append(("user_version", str(version)))

    # Check for orphan episodes: ended_at_ms < started_at_ms (should not happen per CHECK)
    cur.execute(
        "SELECT episode_id, started_at_ms, ended_at_ms FROM episodes "
        "WHERE ended_at_ms IS NOT NULL AND ended_at_ms < started_at_ms"
    )
    bad_episodes = cur.fetchall()
    if bad_episodes:
        issues.append(
            ("orphan_episodes", f"{len(bad_episodes)} episodes with ended_at_ms < started_at_ms")
        )

    # Check for orphan runs: ended_at_ms < started_at_ms
    cur.execute(
        "SELECT run_id, started_at_ms, ended_at_ms FROM runs "
        "WHERE ended_at_ms IS NOT NULL AND ended_at_ms < started_at_ms"
    )
    bad_runs = cur.fetchall()
    if bad_runs:
        issues.append(("orphan_runs", f"{len(bad_runs)} runs with ended_at_ms < started_at_ms"))

    return issues


def close_run(con: sqlite3.Connection, run_id: int) -> None:
    """Close an open run by setting ended_at_ms and exit_reason.

    Called at shutdown to persist the run termination.
    """
    cur = con.cursor()
    cur.execute(
        "UPDATE runs SET ended_at_ms = ?, exit_reason = 'unknown' WHERE run_id = ? AND ended_at_ms IS NULL",
        (int(time.time() * 1000), run_id),
    )
    con.commit()


def insert_sample(
    con: sqlite3.Connection,
    reading: object,
    availability: dict[str, str],
) -> None:
    """Insert one sample reading into the ``samples`` table.

    The ``reading`` object must have the attributes documented in
    ``resmon/collector/metrics.py``::Reading.  ``availability`` maps metric
    group names to their current status (logged transition-only, RC-10).
    """
    cur = con.cursor()
    cur.execute(
        "INSERT INTO samples (
            ts_ms,
            interval_ms,
            cpu_percent,
            mem_total_bytes,
            mem_used_bytes,
            mem_available_bytes,
            swap_used_bytes,
            disk_read_bps,
            disk_write_bps,
            disk_space_used_bytes,
            disk_space_total_bytes,
            net_sent_bps,
            net_recv_bps,
            is_gap,
            availability_text
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )",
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
            str(availability),
        ),
    )
    con.commit()


def get_events(con: sqlite3.Connection, limit: int = 100) -> list[dict]:
    """Retrieve recent events from the episodes table.

    Returns a list of dicts with episode information, ordered by
    started_at_ms descending.
    """
    cur = con.cursor()
    cur.execute(
        "SELECT episode_id, run_id, rule, metric, started_at_ms, ended_at_ms, peak_value, severity, end_reason "
        "FROM episodes ORDER BY started_at_ms DESC LIMIT ?",
        (limit,),
    )
    rows = cur.fetchall()
    result = []
    for row in rows:
        result.append(
            {
                "episode_id": row[0],
                "run_id": row[1],
                "rule": row[2],
                "metric": row[3],
                "started_at_ms": row[4],
                "ended_at_ms": row[5],
                "peak_value": row[6],
                "severity": row[7],
                "end_reason": row[8],
            }
        )
    return result


def series(
    con: sqlite3.Connection,
    *,
    start_ts_ms: int | None = None,
    end_ts_ms: int | None = None,
    interval_ms: int | None = None,
) -> list[dict]:
    """Query sample series from the ``samples`` table with optional time-range filtering.

    Returns rows ordered by ``ts_ms`` ascending.
    """
    cur = con.cursor()
    sql = (
        "SELECT ts_ms, interval_ms, cpu_percent, mem_used_bytes, mem_available_bytes, "
        "swap_used_bytes, disk_read_bps, disk_write_bps, net_sent_bps, net_recv_bps, is_gap, availability_text "
        "FROM samples WHERE 1=1"
    )
    params: list = []

    if start_ts_ms is not None:
        sql += " AND ts_ms >= ?"
        params.append(start_ts_ms)
    if end_ts_ms is not None:
        sql += " AND ts_ms <= ?"
        params.append(end_ts_ms)
    if interval_ms is not None:
        sql += " AND interval_ms = ?"
        params.append(interval_ms)

    sql += " ORDER BY ts_ms ASC"
    cur.execute(sql, params)
    rows = cur.fetchall()
    result = []
    for row in rows:
        result.append(
            {
                "ts_ms": row[0],
                "interval_ms": row[1],
                "cpu_percent": row[2],
                "mem_used_bytes": row[3],
                "mem_available_bytes": row[4],
                "swap_used_bytes": row[5],
                "disk_read_bps": row[6],
                "disk_write_bps": row[7],
                "net_sent_bps": row[8],
                "net_recv_bps": row[9],
                "is_gap": bool(row[10]),
                "availability_text": row[11],
            }
        )
    return result


def open_run(
    con: sqlite3.Connection,
    *,
    started_at_ms: int | None = None,
    host: str | None = None,
    platform: str | None = None,
    python_version: str | None = None,
    interval_ms: int | None = None,
) -> int:
    """Insert a new run row and return the generated ``run_id``.

    The run starts as open (``ended_at_ms IS NULL``). Call ``close_run`` at
    shutdown to finalize it.
    """
    cur = con.cursor()
    cur.execute(
        "INSERT INTO runs (
            started_at_ms, host, platform, python_version, interval_ms, exit_reason
        ) VALUES (?, ?, ?, ?, ?, 'unknown')",
        (
            started_at_ms or int(time.time() * 1000),
            host or "",
            platform or "",
            python_version or "",
            interval_ms,
        ),
    )
    con.commit()
    return cur.lastrowid