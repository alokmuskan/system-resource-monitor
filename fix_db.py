#!/usr/bin/env python3
"""Generate fixed db.py file"""

import os

# Read the target path
db_path = os.path.join(os.getcwd(), 'resmon', 'storage', 'db.py')

# Content to write - using escaped quotes properly
content = '''"""Database storage module for resmon.

Provides SQLite-based storage for system resource monitoring data:
samples, collector runs, and anomaly episodes.
"""

from __future__ import annotations

import sqlite3
import time as _time


def init_schema(con: sqlite3.Connection) -> None:
    """Create the initial schema if it does not exist (DATABASE_DESIGN.md §3).

    Tables:
      - ``samples``: one row per tick, UTC epoch ms, interval, all metrics
      - ``runs``: one row per collector session, start/end, exit reason
      - ``episodes``: anomaly episode state (open/closed), per (rule, metric)
    """
    cur = con.cursor()

    # !!schema version=1 - increment on any structural change; startup repair checks this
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
            availability_text TEXT NOT NULL DEFAULT '{}'
        )"
    )

    cur.execute(
        "CREATE TABLE IF NOT EXISTS episodes (
            episode_id    INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id        INTEGER NOT NULL,
            rule          TEXT NOT NULL,        # e.g. 'static_cpu', 'zscore_cpu'
            metric        TEXT NOT NULL,        # e.g. 'cpu', 'memory', 'disk_read'
            started_at_ms INTEGER NOT NULL,
            ended_at_ms   INTEGER,
            peak_value    REAL NOT NULL,
            severity      TEXT NOT NULL DEFAULT 'warning',  # 'warning' | 'critical'
            end_reason    TEXT NOT NULL DEFAULT 'unknown',  # 'collector_gap', 'shutdown_unknown', 'threshold_clear'
            # Persistence invariant: ended_at_ms IS NULL => episode is still open.
            # Open episodes are never pruned (FR-17).
            CHECK (ended_at_ms IS NULL OR ended_at_ms >= started_at_ms)
        )"
    )

    # Indexes for common query patterns (DATABASE_DESIGN.md §5)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_samples_ts ON samples(ts_ms)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_samples_is_gap ON samples(is_gap)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_episodes_run_rule ON episodes(run_id, rule)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_episodes_metric ON episodes(metric)")

    con.commit()


def open_run(con, host, platform, python_version, interval_ms) -> int:
    """Open a new collector run, returning the run_id."""
    cur = con.cursor()
    cur.execute(
        """INSERT INTO collector_runs
        (started_at_ms, host, platform, python_version, psutil_version, app_version, sample_interval_ms)
        VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            int(_time.time() * 1000),
            host,
            platform,
            python_version,
            "0.0.0",  # psutil_version placeholder
            "0.1.0",  # app_version placeholder
            interval_ms,
        ),
    )
    con.commit()
    return cur.lastrowid


def close_run(con, run_id: int) -> None:
    """Close a collector run, setting ended_at_ms and exit_reason."""
    con.execute(
        """UPDATE collector_runs
        SET ended_at_ms = (SELECT COALESCE(MAX(ts_ms), started_at_ms) FROM samples),
            exit_reason = 'shutdown_unknown'
        WHERE id = ? AND ended_at_ms IS NULL""",
        (run_id,),
    )
    con.commit()


def quick_check(con: sqlite3.Connection) -> list[tuple[str, str]]:
    """Check the database for issues and return a list of (tag, description) tuples."""
    issues: list[tuple[str, str]] = []
    cur = con.cursor()

    # Check WAL mode
    cur.execute("PRAGMA journal_mode")
    mode = cur.fetchone()[0]
    if mode != "WAL":
        issues.append(("journal_mode", f"journal_mode is {mode}, expected WAL"))

    # Check user_version
    cur.execute("PRAGMA user_version")
    version = cur.fetchone()[0]
    issues.append(("user_version", f"user_version = {version}"))

    # Check that required tables exist
    cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = {r[0] for r in cur.fetchall()}
    for required in ["samples", "runs", "episodes"]:
        if required not in tables:
            issues.append((f"missing_table_{required}", f"required table '{required}' is missing"))

    return issues


def series(con: sqlite3.Connection, start_ts_ms: int | None = None, end_ts_ms: int | None = None) -> list[dict]:
    """Query samples within an optional time range.

    Returns a list of dicts with column names as keys.
    """
    cur = con.cursor()

    if start_ts_ms is not None and end_ts_ms is not None:
        cur.execute(
            """SELECT ts_ms, interval_ms, cpu_percent, mem_total_bytes, mem_used_bytes,
                   mem_available_bytes, disk_read_bps, disk_write_bps,
                   disk_space_used_bytes, disk_space_total_bytes,
                   net_sent_bps, net_recv_bps, is_gap
              FROM samples
              WHERE ts_ms BETWEEN ? AND ?
              ORDER BY ts_ms ASC""",
            (start_ts_ms, end_ts_ms),
        )
    else:
        cur.execute(
            """SELECT ts_ms, interval_ms, cpu_percent, mem_total_bytes, mem_used_bytes,
                   mem_available_bytes, disk_read_bps, disk_write_bps,
                   disk_space_used_bytes, disk_space_total_bytes,
                   net_sent_bps, net_recv_bps, is_gap
              FROM samples
              ORDER BY ts_ms ASC"""
        )

    columns = [desc[0] for desc in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def insert_sample(con, reading, availability: dict) -> None:
    """Insert a sample into the database.

    Args:
        con: sqlite3 Connection
        reading: Reading named tuple
        availability: dict with availability status per category
    """
    cur = con.cursor()
    cur.execute(
        """INSERT INTO samples
        (ts_ms, interval_ms, cpu_percent, mem_total_bytes, mem_used_bytes,
         mem_available_bytes, swap_used_bytes, disk_read_bps, disk_write_bps,
         disk_space_used_bytes, disk_space_total_bytes, net_sent_bps, net_recv_bps, is_gap, availability_text)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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


def prune(con, retention_days: dict[str, int] | None = None) -> dict[str, int]:
    """Prune old data from the database based on retention rules.

    Args:
        con: sqlite3 Connection
        retention_days: dict with keys 'samples', 'events', 'runs' specifying
            retention in days. Defaults to {'samples': 7, 'events': 90, 'runs': 90}.

    Returns:
        dict with counts of deleted rows per category.
    """
    if retention_days is None:
        retention_days = {"samples": 7, "events": 90, "runs": 90}

    now_ms = int(_time.time() * 1000)
    deleted: dict[str, int] = {"samples": 0, "events": 0, "runs": 0}
    cutoffs: dict[str, int] = {}

    # Compute cutoffs
    for key, days in retention_days.items():
        cutoffs[key] = now_ms - days * 86_400_000

    # Prune samples
    if "samples" in cutoffs:
        cutoff = cutoffs["samples"]
        cur = con.cursor()
        cur.execute(
            """DELETE FROM samples
        WHERE ts_ms IN (SELECT ts_ms FROM samples WHERE ts_ms < ? ORDER BY ts_ms LIMIT 20000)""",
            (cutoff,),
        )
        deleted["samples"] = cur.rowcount

    # Prune closed anomaly events (open episodes are never pruned)
    if "events" in cutoffs:
        cutoff = cutoffs["events"]
        cur = con.cursor()
        cur.execute(
            """DELETE FROM anomaly_events
        WHERE ended_at_ms IS NOT NULL AND started_at_ms < ?""",
            (cutoff,),
        )
        deleted["events"] = cur.rowcount

    # Prune closed runs
    if "runs" in cutoffs:
        cutoff = cutoffs["runs"]
        cur = con.cursor()
        cur.execute(
            """DELETE FROM collector_runs
        WHERE ended_at_ms IS NOT NULL AND started_at_ms < ?""",
            (cutoff,),
        )
        deleted["runs"] = cur.rowcount

    con.commit()
    return deleted
'''

with open(db_path, 'w', encoding='utf-8') as f:
    f.write(content)

print(f'Written {db_path}')