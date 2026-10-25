"""Database storage module for resmon.

Provides SQLite-based storage for system resource monitoring data:
samples, collector runs, and anomaly episodes.
"""
from __future__ import annotations

import sqlite3
import time as _time


def init_schema(con):
    """Create the initial schema if it does not exist."""
    cur = con.cursor()
    cur.execute(
        "CREATE TABLE IF NOT EXISTS runs ("
        "run_id        INTEGER PRIMARY KEY,"
        "started_at_ms INTEGER NOT NULL,"
        "ended_at_ms   INTEGER,"
        "exit_reason   TEXT NOT NULL DEFAULT 'unknown',"
        "host          TEXT NOT NULL,"
        "platform      TEXT NOT NULL,"
        "python_version TEXT NOT NULL,"
        "psutil_version TEXT NOT NULL,"
        "interval_ms   INTEGER NOT NULL,"
        "db_version    INTEGER NOT NULL DEFAULT 1"
        ")"
    )
    cur.execute(
        "CREATE TABLE IF NOT EXISTS samples ("
        "ts_ms         INTEGER PRIMARY KEY,"
        "interval_ms   INTEGER NOT NULL,"
        "cpu_percent   REAL,"
        "mem_total_bytes INTEGER,"
        "mem_used_bytes INTEGER,"
        "mem_available_bytes INTEGER,"
        "swap_used_bytes INTEGER,"
        "disk_read_bps   REAL,"
        "disk_write_bps  REAL,"
        "disk_space_used_bytes INTEGER,"
        "disk_space_total_bytes INTEGER,"
        "net_sent_bps    REAL,"
        "net_recv_bps    REAL,"
        "is_gap        INTEGER NOT NULL DEFAULT 0,"
        "availability_text TEXT NOT NULL DEFAULT '{}'"
        ")"
    )
    cur.execute(
        "CREATE TABLE IF NOT EXISTS episodes ("
        "episode_id    INTEGER PRIMARY KEY AUTOINCREMENT,"
        "run_id        INTEGER NOT NULL,"
        "rule          TEXT NOT NULL,"
        "metric        TEXT NOT NULL,"
        "started_at_ms INTEGER NOT NULL,"
        "ended_at_ms   INTEGER,"
        "peak_value    REAL NOT NULL,"
        "severity      TEXT NOT NULL DEFAULT 'warning',"
        "end_reason    TEXT NOT NULL DEFAULT 'unknown',"
        "CHECK (ended_at_ms IS NULL OR ended_at_ms >= started_at_ms)"
        ")"
    )
    cur.execute("CREATE INDEX IF NOT EXISTS ix_samples_ts ON samples(ts_ms)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_samples_is_gap ON samples(is_gap)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_episodes_run_rule ON episodes(run_id, rule)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_episodes_metric ON episodes(metric)")
    con.commit()


def open_run(con, host, platform, python_version, interval_ms):
    """Open a new collector run, returning the run_id."""
    cur = con.cursor()
    cur.execute(
        "INSERT INTO runs "
        "(started_at_ms, host, platform, python_version, psutil_version, exit_reason, interval_ms) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            int(_time.time() * 1000),
            host,
            platform,
            python_version,
            "0.0.0",
            "unknown",
            interval_ms,
        ),
    )
    con.commit()
    return cur.lastrowid


def close_run(con, run_id):
    """Close a collector run, setting ended_at_ms and exit_reason."""
    con.execute(
        "UPDATE runs "
        "SET ended_at_ms = (SELECT COALESCE(MAX(ts_ms), started_at_ms) FROM samples), "
        "    exit_reason = 'unknown' "
        "WHERE run_id = ? AND ended_at_ms IS NULL",
        (run_id,),
    )
    con.commit()


def quick_check(con):
    """Check the database for issues and return a list of (tag, description) tuples."""
    issues = []
    cur = con.cursor()
    cur.execute("PRAGMA journal_mode")
    mode = cur.fetchone()[0]
    if mode != "WAL":
        issues.append(("journal_mode", f"journal_mode is {mode}, expected WAL"))
    cur.execute("PRAGMA user_version")
    version = cur.fetchone()[0]
    issues.append(("user_version", f"user_version = {version}"))
    cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = {r[0] for r in cur.fetchall()}
    for required in ["samples", "runs", "episodes"]:
        if required not in tables:
            issues.append((f"missing_table_{required}", f"required table '{required}' is missing"))
    return issues


def series(con, start_ts_ms=None, end_ts_ms=None):
    """Query samples within an optional time range."""
    cur = con.cursor()
    if start_ts_ms is not None and end_ts_ms is not None:
        cur.execute(
            "SELECT ts_ms, interval_ms, cpu_percent, mem_total_bytes, mem_used_bytes, "
            "mem_available_bytes, disk_read_bps, disk_write_bps, "
            "disk_space_used_bytes, disk_space_total_bytes, "
            "net_sent_bps, net_recv_bps, is_gap "
            "FROM samples "
            "WHERE ts_ms BETWEEN ? AND ? "
            "ORDER BY ts_ms ASC",
            (start_ts_ms, end_ts_ms),
        )
    else:
        cur.execute(
            "SELECT ts_ms, interval_ms, cpu_percent, mem_total_bytes, mem_used_bytes, "
            "mem_available_bytes, disk_read_bps, disk_write_bps, "
            "disk_space_used_bytes, disk_space_total_bytes, "
            "net_sent_bps, net_recv_bps, is_gap "
            "FROM samples "
            "ORDER BY ts_ms ASC"
        )
    columns = [desc[0] for desc in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def insert_sample(con, reading, availability):
    """Insert a sample into the database."""
    cur = con.cursor()
    cur.execute(
        "INSERT INTO samples "
        "(ts_ms, interval_ms, cpu_percent, mem_total_bytes, mem_used_bytes, "
        "mem_available_bytes, swap_used_bytes, disk_read_bps, disk_write_bps, "
        "disk_space_used_bytes, disk_space_total_bytes, net_sent_bps, net_recv_bps, is_gap, availability_text) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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


def prune(con, retention_days=None):
    """Prune old data from the database based on retention rules."""
    if retention_days is None:
        retention_days = {"samples": 7, "events": 90, "runs": 90}
    now_ms = int(_time.time() * 1000)
    deleted = {"samples": 0, "events": 0, "runs": 0}
    cutoffs = {}
    for key, days in retention_days.items():
        cutoffs[key] = now_ms - days * 86400000
    if "samples" in cutoffs:
        cutoff = cutoffs["samples"]
        cur = con.cursor()
        cur.execute(
            "DELETE FROM samples "
            "WHERE ts_ms IN (SELECT ts_ms FROM samples WHERE ts_ms < ? ORDER BY ts_ms LIMIT 20000)",
            (cutoff,),
        )
        deleted["samples"] = cur.rowcount
    if "events" in cutoffs:
        cutoff = cutoffs["events"]
        cur = con.cursor()
        cur.execute(
            "DELETE FROM episodes "
            "WHERE ended_at_ms IS NOT NULL AND started_at_ms < ?",
            (cutoff,),
        )
        deleted["events"] = cur.rowcount
    if "runs" in cutoffs:
        cutoff = cutoffs["runs"]
        cur = con.cursor()
        cur.execute(
            "DELETE FROM runs "
            "WHERE ended_at_ms IS NOT NULL AND started_at_ms < ?",
            (cutoff,),
        )
        deleted["runs"] = cur.rowcount
    con.commit()
    return deleted
