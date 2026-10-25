from __future__ import annotations

import sqlite3
import time as _time


def connect(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA user_version = 1")
    init_schema(con)
    return con


def init_schema(con: sqlite3.Connection) -> None:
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


def open_run(con: sqlite3.Connection, host: str, platform: str, python_version: str, interval_ms: int) -> int:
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


def close_run(con: sqlite3.Connection, run_id: int) -> None:
    con.execute(
        "UPDATE runs "
        "SET ended_at_ms = (SELECT COALESCE(MAX(ts_ms), started_at_ms) FROM samples), "
        "    exit_reason = 'unknown' "
        "WHERE run_id = ? AND ended_at_ms IS NULL",
        (run_id,),
    )
    con.commit()


def quick_check(con: sqlite3.Connection):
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
    # Check for orphan runs (open runs exist but no samples in the database)
    if "runs" in tables:
        cur.execute(
            "SELECT COUNT(*) FROM runs WHERE ended_at_ms IS NULL"
        )
        open_runs = cur.fetchone()[0]
        cur.execute(
            "SELECT COUNT(*) FROM samples"
        )
        sample_count = cur.fetchone()[0]
        if open_runs > 0 and sample_count == 0:
            issues.append(("orphan_runs", f"found {open_runs} orphan run(s) with no samples"))
    # Check for orphan episodes (episodes with non-existent run_id)
    if "episodes" in tables and "runs" in tables:
        cur.execute(
            "SELECT COUNT(*) FROM episodes e LEFT JOIN runs r ON e.run_id = r.run_id "
            "WHERE r.run_id IS NULL"
        )
        orphan_episode_count = cur.fetchone()[0]
        if orphan_episode_count > 0:
            issues.append(("orphan_episodes", f"found {orphan_episode_count} orphan episode(s) with invalid run_id"))
    return issues


def series(con: sqlite3.Connection, start_ts_ms: int | None = None, end_ts_ms: int | None = None) -> list[dict]:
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


def insert_sample(con: sqlite3.Connection, reading, availability: dict) -> None:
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


def prune(con: sqlite3.Connection, retention_days: dict | None = None) -> dict:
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